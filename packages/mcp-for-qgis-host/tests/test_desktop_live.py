# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""QGIS Desktop live mode, end to end: the real plugin in a GUI QGIS, driven over its socket.

The harness (``desktop_harness.py``) runs the plugin in its own process with a real map canvas,
message bar and approval dialog; the "user" is scripted through a control file (dialog answers,
mouse clicks on the canvas, user actions). These tests talk to it exactly as the MCP for QGIS server
does: NDJSON over 127.0.0.1 after a token handshake.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

HARNESS = Path(__file__).with_name("desktop_harness.py")
UPP_TOLERANCE = 2.5  # pixels of slack when comparing clicked coordinates


class Harness:
    """A running QGIS stand-in with the plugin."""

    def __init__(self, root: Path, settings: dict[str, Any] | None = None,
                 env: dict[str, str] | None = None) -> None:  # fmt: skip
        self.root = root
        self.desk = root / "desk"
        self.control_path = root / "control.json"
        self.control_path.write_text("{}")
        env = {
            **os.environ,
            "MCP_FOR_QGIS_DESKTOP_DIR": str(self.desk),
            "HARNESS_PROFILE": str(root / "profile"),
            "HARNESS_CONTROL": str(self.control_path),
            "HARNESS_SETTINGS": json.dumps(settings or {}),
            "PYTHONNOUSERSITE": "1",
            # Offscreen by default. HARNESS_QPA=xcb with DISPLAY set (an Xvfb) runs the same
            # tests in a real X window. No session manager: Qt would wait for it at start.
            "QT_QPA_PLATFORM": os.environ.get("HARNESS_QPA", "offscreen"),
            "SESSION_MANAGER": "",
            # Its own temp folder (always writable by policy), so other paths can be refused.
            "TMPDIR": str(root / "tmp"),
            **(env or {}),
        }
        (root / "tmp").mkdir(exist_ok=True)
        self.stderr = open(root / "stderr.txt", "w")  # noqa: SIM115 - closed in stop()
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(HARNESS)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.stderr, env=env, text=True,
        )  # fmt: skip
        self.lines: list[str] = []
        line = ""
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()  # type: ignore[union-attr]
            if not line or line.startswith("READY"):
                break
        if not line.startswith("READY"):
            self.stop()
            raise RuntimeError("harness did not start:\n" + (root / "stderr.txt").read_text())
        _, port, self.name = line.split()
        self.port = int(port)
        threading.Thread(target=self._read_stdout, daemon=True).start()

    def _read_stdout(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self.lines.append(line.strip())

    def connection_file(self) -> Path:
        return next(self.desk.glob("*.json"))

    def token(self) -> str:
        return json.loads(self.connection_file().read_text())["token"]

    def control(self, **values: Any) -> None:
        self.control_path.write_text(json.dumps(values))

    def act(self, *actions: str, wait: float = 0.6) -> None:
        stamp = time.monotonic_ns()
        self.control(actions=[{"id": f"{stamp}-{i}", "do": a} for i, a in enumerate(actions)])
        time.sleep(wait)

    def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def client(self, **hello: Any) -> Client:
        return Client(self.port, self.token(), **hello)

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.send("quit")
                self.proc.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(10)
        self.stderr.close()


class Client:
    """The MCP for QGIS server's side of the socket, minus asyncio."""

    def __init__(self, port: int, token: str | None, *, handshake: bool = True,
                 **hello: Any) -> None:  # fmt: skip
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=60)
        self.file = self.sock.makefile("rwb")
        self.next_id = 0
        if handshake:
            reply = self.rpc("host.hello", {"protocol_versions": [1], "token": token,
                                            "client": {"name": "pytest", "version": "1"},
                                            **hello})  # fmt: skip
            assert "result" in reply, reply
            self.host = reply["result"]["host"]

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        self.file.write((json.dumps(msg) + "\n").encode())
        self.file.flush()
        while True:
            line = self.file.readline()
            if not line:
                raise ConnectionError("closed")
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                return reply

    def call(self, name: str, arguments: dict[str, Any] | None = None, **extra: Any) -> Any:
        reply = self.rpc("tools.call", {"name": name, "arguments": arguments or {},
                                        "call_id": f"t{self.next_id}", **extra})  # fmt: skip
        assert "result" in reply, reply
        return reply["result"]

    def ok(self, name: str, arguments: dict[str, Any] | None = None, **extra: Any) -> Any:
        result = self.call(name, arguments, **extra)
        assert not result["is_error"], result
        return result

    def close(self) -> None:
        with contextlib.suppress(OSError):
            # The file object would keep the connection open: end it for the peer now.
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


def _code(result: dict[str, Any]) -> str:
    assert result["is_error"], result
    return str(result["error"]["code"])


def _image(result: dict[str, Any]) -> Any:
    from qgis.PyQt.QtGui import QImage

    data = base64.b64decode(result["images"][0]["data"])
    image = QImage.fromData(data)
    assert not image.isNull()
    return image


def _pixel(result: dict[str, Any], image: Any, x: float, y: float) -> tuple[int, int, int]:
    px = result["data"]["pixels"]
    col = int((x - px["top_left_x"]) / px["map_units_per_pixel"])
    row = int((px["top_left_y"] - y) / px["map_units_per_pixel"])
    c = image.pixelColor(col, row)
    return c.red(), c.green(), c.blue()


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    h = Harness(tmp_path_factory.mktemp("desktop"))
    yield h
    h.stop()


@pytest.fixture
def client(harness: Harness) -> Iterator[Client]:
    harness.control()
    c = harness.client()
    yield c
    c.close()


# --------------------------------------------------------------------------- connection


def test_connection_needs_the_token(harness: Harness) -> None:
    path = harness.connection_file()
    if os.name == "posix":  # Windows: the per-user folder's ACL keeps it private
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    info = json.loads(path.read_text())
    assert info["port"] == harness.port and info["name"] == harness.name
    raw = Client(harness.port, None, handshake=False)
    assert raw.rpc("tools.list")["error"]["code"] == -32002
    assert raw.rpc("host.hello", {"protocol_versions": [1], "token": "x" * 43})["error"]
    raw.close()
    good = harness.client()
    assert good.host["mode"] == "desktop" and good.host["confirm"] is True
    # Background jobs write into QGIS's Processing temp folder (deleted when QGIS exits).
    assert "processing_" in good.host["temp_folder"] and Path(good.host["temp_folder"]).is_dir()
    names = {t["name"] for t in good.rpc("tools.list")["result"]["toolsets"]}
    assert {"workspace", "canvas", "selection", "ask", "layers", "processing"} <= names
    good.close()


def test_shutdown_never_closes_qgis(harness: Harness) -> None:
    c = harness.client()
    assert c.rpc("host.shutdown")["result"] == {}
    time.sleep(0.5)
    assert harness.proc.poll() is None
    again = harness.client()  # QGIS still serves
    assert not again.call("workspace.context")["is_error"]
    again.close()


# --------------------------------------------------------------------------- seeing


def test_context_describes_the_workspace(client: Client) -> None:
    data = client.ok("workspace.context")["data"]
    names = [layer["name"] for layer in data["layers"]]
    assert names[:2] == ["parcels", "wells"]
    parcels = data["layers"][0]
    assert parcels["features"] == 12 and parcels["visible"] and parcels["crs"] == "EPSG:32644"
    assert data["canvas"]["crs"] == "EPSG:32644" and data["canvas"]["shown"]
    assert data["project_crs"] == "EPSG:32644"


def test_view_shows_the_canvas_with_true_coordinates(client: Client) -> None:
    client.ok("canvas.set_view", {"extent": {"xmin": 499500, "ymin": 2999500,
                                              "xmax": 504500, "ymax": 3003500}})  # fmt: skip
    result = client.ok("canvas.view")
    data = result["data"]
    assert data["source"] == "screen" and data["grid_interval"] == 1000.0
    image = _image(result)
    assert [image.width(), image.height()] == data["image_sent"]
    inside = _pixel(result, image, 500450, 3000450)  # middle of parcel p00
    gap = _pixel(result, image, 500950, 3000450)  # between parcels
    assert inside != gap
    assert gap[0] > 230 and gap[1] > 230 and gap[2] > 230  # white background


def test_set_view_reports_the_extent_actually_shown(client: Client) -> None:
    asked = {"xmin": 500000, "ymin": 3000000, "xmax": 502000, "ymax": 3000500}
    data = client.ok("canvas.set_view", {"extent": asked})["data"]
    ext = data["extent"]
    assert ext["xmin"] <= asked["xmin"] and ext["xmax"] >= asked["xmax"]
    assert ext["ymin"] <= asked["ymin"] and ext["ymax"] >= asked["ymax"]
    assert ext["ymax"] - ext["ymin"] > 600  # widened to the canvas shape, and said so
    scaled = client.ok("canvas.set_view", {"center": {"x": 81.0, "y": 27.1, "crs": "EPSG:4326"},
                                           "scale": 5000})["data"]  # fmt: skip
    assert abs(scaled["scale"] - 5000) < 1


def test_highlight_points_at_features_and_clears(client: Client) -> None:
    client.ok("canvas.set_view", {"extent": {"xmin": 499800, "ymin": 2999800,
                                              "xmax": 502200, "ymax": 3002200}})  # fmt: skip
    data = client.ok("canvas.highlight", {"layer": "parcels", "filter": "\"name\" = 'p00'",
                                          "seconds": 0})["data"]  # fmt: skip
    assert data["count"] == 1 and data["extent"]["xmin"] == 500000
    for source in ("screen", "render"):
        result = client.ok("canvas.view", {"source": source, "grid": False})
        r, g, b = _pixel(result, _image(result), 500003, 3000450)  # p00's west edge
        assert r > 180 and g < 120, (source, r, g, b)
    assert client.ok("canvas.clear_highlights")["data"]["count"] == 1
    result = client.ok("canvas.view", {"source": "render", "grid": False})
    r, g, b = _pixel(result, _image(result), 500003, 3000450)
    assert not (r > 180 and g < 120)
    missing = client.ok("canvas.highlight", {"layer": "parcels", "fids": [1, 999]})
    assert missing["data"]["count"] == 1
    assert any(w["code"] == "not_found" for w in missing["warnings"])
    client.ok("canvas.clear_highlights")
    # "Highlight the result layer": a layer alone means all of its features.
    assert client.ok("canvas.highlight", {"layer": "parcels"})["data"]["count"] == 12
    client.ok("canvas.clear_highlights")


def test_selection_round_trip(client: Client) -> None:
    data = client.ok("selection.set", {"layer": "parcels", "filter": "\"name\" LIKE 'p1%'"})["data"]
    assert data["count"] == 3
    got = client.ok("selection.get", {"layer": "parcels", "attributes": True, "limit": 2})
    layer = got["data"]["layers"][0]
    assert layer["truncated"] and len(layer["fids"]) == 2
    assert [row["fid"] for row in layer["attributes"]] == layer["fids"]
    assert all(row["name"].startswith("p1") for row in layer["attributes"])
    added = client.ok("selection.set", {"layer": "parcels", "fids": [1], "mode": "add"})
    assert added["data"]["count"] == 4
    boxed = client.ok("selection.set", {"layer": "parcels", "mode": "replace", "extent": {
        "xmin": 499990, "ymin": 2999990, "xmax": 500950, "ymax": 3000950}})  # fmt: skip
    assert boxed["data"]["fids"] == [1]
    assert client.ok("selection.clear")["data"]["layers"][0]["layer"] == "parcels"
    assert client.ok("selection.get")["data"]["total"] == 0
    assert _code(client.call("selection.set", {"layer": "parcels", "filter": '"nam" = 1'}))


# --------------------------------------------------------------------------- asking the user

EXPECTED = {
    "point": [[501450, 3001450]],
    "points": [[500450, 3000450], [502450, 3002450]],
    "line": [[500000, 3000000], [502000, 3001000], [503000, 3003000]],
    "polygon": [[500000, 3000000], [503000, 3000000], [503000, 3002000]],
    "rectangle": [[500100, 3000100], [502800, 3001800]],
}


@pytest.mark.parametrize("kind", sorted(EXPECTED))
def test_ask_on_map_returns_what_the_user_clicked(client: Client, kind: str) -> None:
    client.ok("canvas.set_view", {"extent": {"xmin": 499500, "ymin": 2999500,
                                              "xmax": 504500, "ymax": 3003500}})  # fmt: skip
    upp = client.ok("canvas.view", {"grid": False})["data"]["pixels"]["map_units_per_pixel"]
    data = client.ok("ask.on_map", {"kind": kind, "message": f"Show me a {kind}"})["data"]
    assert data["crs"] == "EPSG:32644" and data["geometry"]
    for (x, y), (ex, ey) in zip(data["points"], EXPECTED[kind], strict=True):
        assert abs(x - ex) <= upp * UPP_TOLERANCE and abs(y - ey) <= upp * UPP_TOLERANCE
    head = {"point": "Point", "points": "MultiPoint", "line": "LineString",
            "polygon": "Polygon", "rectangle": "Polygon"}[kind]  # fmt: skip
    assert data["geometry"].startswith(head)


def test_ask_features_toggles_picks_and_reprojects(client: Client) -> None:
    client.ok("canvas.set_view", {"extent": {"xmin": 499500, "ymin": 2999500,
                                              "xmax": 504500, "ymax": 3003500}})  # fmt: skip
    data = client.ok("ask.on_map", {"kind": "features", "layer": "parcels",
                                    "message": "Pick the parcels"})["data"]  # fmt: skip
    assert [f["attributes"]["name"] for f in data["features"]] == ["p00", "p21"]  # p10 unpicked
    point = client.ok("ask.on_map", {"kind": "point", "message": "Where?",
                                     "crs": "EPSG:4326"})["data"]  # fmt: skip
    lon, lat = point["points"][0]
    assert point["crs"] == "EPSG:4326" and 80 < lon < 82 and 26 < lat < 28


def test_ask_cancel_restores_the_map_tool(harness: Harness, client: Client) -> None:
    before = client.ok("workspace.context")["data"]["canvas"]["map_tool"]
    harness.control(clicks={"polygon": "cancel"})
    result = client.call("ask.on_map", {"kind": "polygon", "message": "Draw the AOI"})
    assert _code(result) == "user_cancelled"
    assert client.ok("workspace.context")["data"]["canvas"]["map_tool"] == before
    assert _code(client.call("ask.on_map", {"kind": "features", "message": "x"})) == (
        "invalid_arguments"
    )


def test_calls_from_two_clients_never_interleave(harness: Harness, client: Client) -> None:
    """An ask waiting in a nested event loop must not let another call run underneath it."""
    harness.control(clicks={"point": "delay:1.5"})
    other = harness.client()
    times: dict[str, float] = {}

    def ask() -> None:
        client.ok("ask.on_map", {"kind": "point", "message": "Click"})
        times["ask"] = time.monotonic()

    thread = threading.Thread(target=ask)
    thread.start()
    time.sleep(0.4)
    other.ok("workspace.context")
    times["context"] = time.monotonic()
    thread.join(30)
    other.close()
    # Interleaved, the context call would return about 1.1 s before the ask. Not interleaved,
    # both answers arrive together and the two threads may note them in either order (CI).
    assert times["context"] >= times["ask"] - 0.25


# --------------------------------------------------------------------------- safety


def test_approval_dialog_deny_allow_remember(harness: Harness, client: Client) -> None:
    confirm = {"confirm": {"tool": "layers_rename", "message": "Rename wells"}}
    harness.control(approve="deny")
    refused = client.call("layers.rename", {"layer": "wells", "name": "wells"}, **confirm)
    assert _code(refused) == "not_approved"
    harness.control(approve="allow")
    assert not client.call("layers.rename", {"layer": "wells", "name": "wells"},
                           **confirm)["is_error"]  # fmt: skip
    harness.control(approve="remember")
    assert not client.call("layers.rename", {"layer": "wells", "name": "wells"},
                           **confirm)["is_error"]  # fmt: skip
    harness.control(approve="deny")  # remembered: no dialog this time, so no denial
    assert not client.call("layers.rename", {"layer": "wells", "name": "wells"},
                           **confirm)["is_error"]  # fmt: skip
    fresh = harness.client()  # "remember" is per connection
    assert _code(fresh.call("layers.rename", {"layer": "wells", "name": "wells"},
                            **confirm)) == "not_approved"  # fmt: skip
    fresh.close()


def test_dont_ask_again_covers_one_target_and_overwrite_asks(
    harness: Harness, client: Client, tmp_path: Path
) -> None:
    """Audit 2026-12-12: one tick approved every later call; overwrite never asked."""
    confirm = {"confirm": {"tool": "layers_rename", "message": "Rename"}}
    harness.control(approve="remember")
    wells = {"layer": "wells", "name": "wells"}
    assert not client.call("layers.rename", wells, **confirm)["is_error"]
    harness.control(approve="deny")
    assert not client.call("layers.rename", wells, **confirm)["is_error"]  # same target
    other = client.call("layers.rename", {"layer": "parcels", "name": "parcels"}, **confirm)
    assert _code(other) == "not_approved"  # another layer is asked again
    out = str(tmp_path / "wells.gpkg")
    assert not client.call("layers.export", {"layer": "wells", "path": out})["is_error"]
    replace = client.call("layers.export", {"layer": "wells", "path": out, "overwrite": True})
    assert _code(replace) == "not_approved"  # replacing a file asks, though export is not
    harness.control(approve="allow")
    assert not client.call("layers.export", {"layer": "wells", "path": out,
                                             "overwrite": True})["is_error"]  # fmt: skip


def test_destructive_tools_ask_by_default(harness: Harness, client: Client) -> None:
    harness.control(approve="deny")
    result = client.call("layers.remove", {"layer": "wells"})  # no confirm from the server
    assert _code(result) == "not_approved"
    assert "wells" in [lyr["name"] for lyr in client.ok("workspace.context")["data"]["layers"]]


def test_pause_refuses_every_call(harness: Harness, client: Client) -> None:
    harness.act("pause")
    assert _code(client.call("workspace.context")) == "paused_by_user"
    harness.act("resume")
    assert not client.call("workspace.context")["is_error"]


def test_user_activity_reaches_the_agent_once(harness: Harness, client: Client) -> None:
    client.ok("workspace.context")  # clear older notes
    client.ok("selection.set", {"layer": "parcels", "fids": [2]})  # the agent's own change
    assert "user_activity" not in client.ok("workspace.context")
    harness.act("select", "add_layer", "move_map")
    result = client.ok("workspace.context")
    notes = result.get("user_activity") or []
    assert any("selected 1 feature" in n for n in notes), notes
    assert any("added 'user pts'" in n for n in notes), notes
    assert any("moved the map" in n for n in notes), notes
    assert "user_activity" not in client.ok("workspace.context")
    recent = client.ok("workspace.context")["data"]["recent_user_activity"]
    assert any("added 'user pts'" in r for r in recent)
    client.ok("selection.clear")


def test_message_bar_and_log(client: Client) -> None:
    client.ok("workspace.notify", {"message": "Highlighted 3 parcels", "level": "success"})
    log = client.ok("workspace.message_log", {"seconds": 60, "limit": 200})["data"]
    assert any("Highlighted 3 parcels" in e["message"] for e in log["entries"])
    shot = client.ok("workspace.screenshot")
    assert _image(shot).width() == shot["data"]["image_sent"][0]


def test_changes_from_desktop_are_journalled_and_revertable(
    harness: Harness, client: Client
) -> None:
    created = client.ok("layers.create", {"name": "scratch", "geometry": "point",
                                          "crs": "EPSG:32644"})  # fmt: skip
    change = created["change"]["id"]
    assert client.ok("changes.list")["data"]["changes"][0]["id"] == change
    assert "change" not in client.ok("canvas.set_view", {"scale": 8000})  # view: not journalled
    names = [lyr["name"] for lyr in client.ok("workspace.context")["data"]["layers"]]
    assert "scratch" in names
    harness.control(approve="allow")  # changes_revert is destructive: the user approves it
    client.ok("changes.revert", {"change_id": change})
    names = [lyr["name"] for lyr in client.ok("workspace.context")["data"]["layers"]]
    assert "scratch" not in names


# --------------------------------------------------------------------------- settings


def test_plugin_settings_restrict_the_ai(tmp_path: Path) -> None:
    folder = tmp_path / "allowed"
    folder.mkdir()
    h = Harness(tmp_path, settings={
        "blocked_tools": "layers_remove\nstyle.*\nprocessing_run", "protected_layers": "parcels",
        "allowed_folders": str(folder), "confirm_destructive": False,
    })  # fmt: skip
    try:
        c = h.client(policy={"protected_layers": ["wells"], "write_roots": None,
                             "python": False, "network": True})  # fmt: skip
        assert _code(c.call("layers.remove", {"layer": "wells"})) == "tool_blocked"
        assert _code(c.call("style.vector", {"layer": "wells"})) == "tool_blocked"
        # a background run reaches QGIS as processing.plan: blocking the run blocks that too
        plan = c.call("processing.plan", {"algorithm": "native:buffer", "parameters": {}})
        assert _code(plan) == "tool_blocked" and "processing.run" in plan["error"]["message"]
        delete = {"layer": "parcels", "filter": "\"name\" = 'p00'"}
        assert _code(c.call("features.delete", delete)) == "protected_layer"
        delete_wells = {"layer": "wells", "filter": '"id" = 1'}  # protected by the server
        assert _code(c.call("features.delete", delete_wells)) == "protected_layer"
        outside = str(tmp_path / "elsewhere.gpkg")
        refused = c.call("layers.export", {"layer": "parcels", "path": outside})
        assert _code(refused) == "path_not_allowed"
        inside = c.call("layers.export", {"layer": "parcels", "path": str(folder / "p.gpkg")})
        assert not inside["is_error"], inside
        c.close()
    finally:
        h.stop()


def test_unload_cleans_up(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    try:
        port = h.port
        h.send("unload")
        deadline = time.monotonic() + 10
        while "UNLOADED" not in h.lines and time.monotonic() < deadline:
            time.sleep(0.1)
        assert "UNLOADED" in h.lines
        assert not list(h.desk.glob("*.json"))
        with pytest.raises((ConnectionRefusedError, TimeoutError)):  # Windows retries: slow
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        assert h.proc.poll() is None  # QGIS keeps running
    finally:
        h.stop()


def test_reload_replaces_the_plugin_cleanly(tmp_path: Path) -> None:
    """Plugin Reloader: unload, drop the modules, load again in the same QGIS."""
    h = Harness(tmp_path)
    try:
        old_port, old_token = h.port, h.token()
        h.send("reload")
        deadline = time.monotonic() + 15
        while not any(x.startswith("READY") for x in h.lines) and time.monotonic() < deadline:
            time.sleep(0.1)
        ready = next(x for x in h.lines if x.startswith("READY"))
        h.port = int(ready.split()[1])
        assert len(list(h.desk.glob("*.json"))) == 1 and h.token() != old_token
        if h.port != old_port:  # the new server may be given the same free port (seen in CI)
            with pytest.raises((ConnectionRefusedError, TimeoutError)):  # Windows retries: slow
                socket.create_connection(("127.0.0.1", old_port), timeout=2).close()
        client = h.client()
        try:
            client.ok("workspace.context")  # clear older notes
            h.act("select", "move_map")
            notes = client.ok("workspace.context").get("user_activity") or []
            assert len([n for n in notes if "selected 1 feature" in n]) == 1, notes
        finally:
            client.close()
        h.send("docks")
        deadline = time.monotonic() + 5
        while not any(x.startswith("DOCKS") for x in h.lines) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert "DOCKS 1" in h.lines
        # Signal handlers of the unloaded plugin must not fire on the user's actions.
        assert "Traceback" not in (tmp_path / "stderr.txt").read_text()
    finally:
        h.stop()


def _send_and_leave(client: Client, name: str, arguments: dict[str, Any], **extra: Any) -> None:
    """Start a call, then disconnect without waiting for the answer."""
    msg = {
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools.call",
        "params": {"name": name, "arguments": arguments, "call_id": "left", **extra},
    }
    client.file.write((json.dumps(msg) + "\n").encode())
    client.file.flush()
    time.sleep(1.0)  # the dialog or map request is up
    client.close()


def test_a_client_that_leaves_does_not_hold_qgis(harness: Harness, client: Client) -> None:
    """Real Desktop run: the approval dialog of a disconnected client stayed open, and its call
    held the one-at-a-time queue, so the next client waited up to the dialog's 5 min timeout."""
    harness.control(approve="wait", clicks={"rectangle": "ignore"})  # the user does nothing
    try:
        confirm = {"confirm": {"tool": "layers_rename", "message": "Rename wells"}}
        _send_and_leave(harness.client(), "layers.rename", {"layer": "wells", "name": "w"},
                        **confirm)  # fmt: skip
        started = time.monotonic()
        client.ok("workspace.context")
        assert time.monotonic() - started < 3, "the abandoned approval dialog held QGIS"
        _send_and_leave(harness.client(), "ask.on_map", {"kind": "rectangle", "message": "x"})
        started = time.monotonic()
        ctx = client.ok("workspace.context")
        assert time.monotonic() - started < 3, "the abandoned map request held QGIS"
        assert ctx["data"]["layers"][-1]["name"] != "w"  # never renamed
    finally:
        harness.control()


# --------------------------------------------------------------------------- audit fixes


def _context(client: Client) -> dict[str, Any]:
    return dict(client.ok("workspace.context")["data"]["canvas"])


def _grid_columns(client: Client, source: str) -> tuple[list[float], list[float]]:
    """Where the vertical grid lines are in the image, and where the coordinates say."""
    plain = client.ok("canvas.view", {"source": source, "grid": False})
    lined = client.ok("canvas.view", {"source": source, "grid": True})
    a, b = _image(plain), _image(lined)
    assert (a.width(), a.height()) == (b.width(), b.height())
    px = lined["data"]["pixels"]
    assert px == plain["data"]["pixels"]
    ext, step = lined["data"]["extent"], lined["data"]["grid_interval"]
    # a row half way between two horizontal lines, clear of every label
    y = (int(ext["ymin"] / step) + 1.5) * step
    row = int((px["top_left_y"] - y) / px["map_units_per_pixel"])
    changed = [col for col in range(a.width()) if a.pixel(col, row) != b.pixel(col, row)]
    found: list[list[int]] = []
    for col in changed:  # neighbouring columns are one line
        if found and col - found[-1][-1] <= 1:
            found[-1].append(col)
        else:
            found.append([col])
    lines = [sum(group) / len(group) for group in found]
    first = int(ext["xmin"] / step) + 1
    count = int(ext["xmax"] / step) - first + 1
    want = [((first + i) * step - px["top_left_x"]) / px["map_units_per_pixel"]
            for i in range(count)]  # fmt: skip
    return lines, [w for w in want if 0.5 <= w <= a.width() - 1.5]


def test_grid_lines_sit_on_their_coordinates_on_a_hidpi_screen(tmp_path: Path) -> None:
    """Audit: with a display scale of 2 the grid was drawn at doubled pixel positions."""
    h = Harness(tmp_path, env={"QT_SCALE_FACTOR": "2"})
    try:
        c = h.client()
        c.ok("canvas.set_view", {"extent": {"xmin": 499500, "ymin": 2999500,
                                            "xmax": 504500, "ymax": 3003500}})  # fmt: skip
        for source in ("screen", "render"):
            lines, want = _grid_columns(c, source)
            assert len(want) >= 4, (source, want)
            assert len(lines) == len(want), (source, lines, want)
            for got, expected in zip(lines, want, strict=True):
                assert abs(got - expected) <= 1.5, (source, lines, want)
            # the picture itself is where the conversion says, too
            view = c.ok("canvas.view", {"source": source, "grid": False})
            image = _image(view)
            assert [image.width(), image.height()] == view["data"]["image_sent"]
            assert _pixel(view, image, 500450, 3000450) != _pixel(view, image, 500950, 3000450)
        c.close()
    finally:
        h.stop()


def test_zoom_to_one_point_keeps_a_usable_view(client: Client) -> None:
    """Audit: zooming to a single highlighted point left a view 0.0000003 map units wide."""
    client.ok("canvas.set_view", {"extent": {"xmin": 499500, "ymin": 2999500,
                                              "xmax": 504500, "ymax": 3003500}})  # fmt: skip
    before = _context(client)
    data = client.ok("canvas.highlight", {"layer": "wells", "zoom": True, "seconds": 0})["data"]
    assert data["count"] == 1
    after = _context(client)
    client.ok("canvas.clear_highlights")
    assert after["scale"] == pytest.approx(before["scale"], rel=1e-6)  # centred, not zoomed
    ext, spot = after["extent"], data["extent"]
    assert (ext["xmin"] + ext["xmax"]) / 2 == pytest.approx(spot["xmin"], abs=1)
    assert (ext["ymin"] + ext["ymax"]) / 2 == pytest.approx(spot["ymin"], abs=1)
    assert ext["xmax"] - ext["xmin"] > 100


def test_highlights_go_with_their_layer(harness: Harness, client: Client) -> None:
    """Audit: a removed layer's highlights stayed on the map for good."""
    client.ok("canvas.clear_highlights")
    harness.control(actions=[{"id": "hl-add", "do": "add_layer", "name": "spots",
                              "point": [501500, 3001500]}])  # fmt: skip
    time.sleep(0.6)
    shown = client.ok("canvas.highlight", {"layer": "spots", "seconds": 0})["data"]
    assert shown["count"] == 1 and shown["total_highlights"] == 1
    other = client.ok("canvas.highlight", {"layer": "parcels", "fids": [1], "seconds": 0})
    assert other["data"]["total_highlights"] == 2
    harness.control(actions=[{"id": "hl-remove", "do": "remove_layer", "name": "spots"}])
    time.sleep(0.6)
    view = client.ok("canvas.view", {"source": "render", "grid": False})
    assert view["data"]["highlights"] == 1  # the parcel's stays
    assert client.ok("canvas.clear_highlights")["data"]["count"] == 1


def test_empty_geometry_is_not_highlighted(client: Client) -> None:
    """Audit: "Polygon EMPTY" was accepted, and every later rendered view failed."""
    for wkt in ("Polygon EMPTY", "Point EMPTY", "GEOMETRYCOLLECTION EMPTY"):
        assert _code(client.call("canvas.highlight", {"geometry": wkt})) == "invalid_arguments"
    assert client.ok("canvas.view", {"source": "render"})["data"]["highlights"] == 0
    client.ok("canvas.clear_highlights")


def test_set_view_changes_nothing_when_an_argument_is_wrong(client: Client) -> None:
    """Audit: the rotation was applied before the other arguments were checked."""
    client.ok("canvas.set_view", {"rotation": 0})
    before = _context(client)
    bad: list[dict[str, Any]] = [
        {"rotation": 30, "scale": -1},
        {"rotation": 30, "extent": "no such layer"},
        {"rotation": 30, "center": {"x": "east"}},
        {"rotation": 30, "selection": "wells"},  # nothing is selected
        {"extent": {"xmin": 500000, "ymin": 3000000, "xmax": 501000, "ymax": 3001000},
         "scale": 0},
    ]  # fmt: skip
    for arguments in bad:
        assert client.call("canvas.set_view", arguments)["is_error"], arguments
        now = _context(client)
        assert now["rotation"] == 0 and now["extent"] == before["extent"], arguments
    turned = client.ok("canvas.set_view", {"rotation": 30, "scale": 20000})["data"]
    assert turned["rotation"] == 30 and abs(turned["scale"] - 20000) < 1
    client.ok("canvas.set_view", {"rotation": 0})


def test_closing_the_request_cancels_it(harness: Harness, client: Client) -> None:
    """Audit: closing the message-bar item left the capture tool active until the timeout."""
    before = _context(client)["map_tool"]
    harness.control(clicks={"point": "close_bar"})
    started = time.monotonic()
    result = client.call("ask.on_map", {"kind": "point", "message": "Where?", "timeout": 10})
    assert _code(result) == "user_cancelled"
    assert time.monotonic() - started < 6  # at once, not after the 10 s timeout
    assert _context(client)["map_tool"] == before


def test_removing_the_layer_ends_a_feature_request(harness: Harness, client: Client) -> None:
    """Audit: the picked-from layer going away ended in a RuntimeError."""
    harness.control(actions=[{"id": "ask-add", "do": "add_layer", "name": "going",
                              "point": [501500, 3001500]}],
                    clicks={"features": "remove_layer"})  # fmt: skip
    time.sleep(0.6)
    started = time.monotonic()
    result = client.call("ask.on_map", {"kind": "features", "layer": "going",
                                        "message": "Pick some", "timeout": 10})  # fmt: skip
    assert _code(result) == "layer_removed" and "going" in result["error"]["message"]
    assert time.monotonic() - started < 6
    assert not client.call("workspace.context")["is_error"]  # QGIS goes on


# --------------------------------------------------------------------------- a responsive window
#
# Audit 2026-12-12: every tool call ran to its end on the GUI thread, so a long call froze the
# QGIS window. The harness has a 20 ms timer on that thread; the longest gap between two ticks
# is how long the window was frozen. "waits off" switches the tools back to their blocking
# waits, which shows the freeze and gives the numbers the responsive path must reproduce.

BIG = 200_000  # points: buffering, drawing or copying them takes around a second
FROZEN_MS = 200  # a window that answers within this feels alive
GRID = "500000,510000,3000000,3010000 [EPSG:32644]"


def _line(h: Harness, prefix: str, since: int, timeout: float = 30.0) -> str:
    """The first line the harness prints after ``since`` that starts with ``prefix``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for line in h.lines[since:]:
            if line.startswith(prefix):
                return line
        time.sleep(0.02)
    raise AssertionError(f"the harness did not print {prefix!r}: {h.lines[since:]}")


def _say(h: Harness, command: str, prefix: str) -> str:
    since = len(h.lines)
    h.send(command)
    return _line(h, prefix, since)


def _frozen(h: Harness, run: Any) -> tuple[Any, int]:
    """Run ``run()``; return its result and the longest freeze of the GUI thread in ms."""
    h.send("ticks reset")
    time.sleep(0.3)
    out = run()
    return out, int(_say(h, "ticks", "TICKS").split()[1])


def _both_ways(h: Harness, run: Any) -> tuple[Any, int, Any, int]:
    """``run()`` as the plugin runs it, then with blocking waits: results and freezes.

    Returns ``(blocking, blocked_ms, waited, waited_ms)``. Fails if the window froze.
    """
    waited, waited_ms = _frozen(h, run)
    _say(h, "waits off", "WAITS")
    try:
        blocking, blocked_ms = _frozen(h, run)
    finally:
        _say(h, "waits on", "WAITS")
    if blocked_ms <= 2 * FROZEN_MS:
        pytest.skip(f"this machine is too fast to show the freeze ({blocked_ms} ms blocking)")
    # A loaded machine (CI) stalls every process now and then, so the bound follows the
    # blocking run measured on the same machine: alive, or at least three times shorter.
    limit = max(FROZEN_MS, blocked_ms // 3)
    assert waited_ms < limit, f"the window froze for {waited_ms} ms ({blocked_ms} ms blocking)"
    return blocking, blocked_ms, waited, waited_ms


def _random_points(c: Client, name: str, count: int = BIG) -> None:
    made = c.ok("processing.run", {
        "algorithm": "native:randompointsinextent",
        "parameters": {"EXTENT": GRID, "POINTS_NUMBER": count, "TARGET_CRS": "EPSG:32644",
                       "OUTPUT": "memory:"},
        "output_names": {"OUTPUT": name},
    })  # fmt: skip
    assert made["data"]["outputs"][0]["feature_count"] == count


def _buffer(layer: str, name: str = "buf") -> dict[str, Any]:
    return {"algorithm": "native:buffer", "output_names": {"OUTPUT": name},
            "parameters": {"INPUT": layer, "DISTANCE": 15, "OUTPUT": "memory:"}}  # fmt: skip


def _summary(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result["data"]["outputs"][0])
    for key in ("layer_id", "layer_name", "value"):
        out.pop(key, None)
    return out


def _layer_names(c: Client) -> list[str]:
    return [lyr["name"] for lyr in c.ok("workspace.context")["data"]["layers"]]


def _in_background(run: Any) -> tuple[threading.Thread, dict[str, Any]]:
    box: dict[str, Any] = {}

    def target() -> None:
        box["result"] = run()
        box["at"] = time.monotonic()

    thread = threading.Thread(target=target)
    thread.start()
    return thread, box


@pytest.fixture(scope="module")
def busy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    """A QGIS of its own for the long calls, with a big in-memory layer 'big'."""
    h = Harness(tmp_path_factory.mktemp("busy"), settings={"confirm_destructive": False})
    try:
        c = h.client()
        _random_points(c, "big")
        c.close()
        yield h
    finally:
        h.stop()


@pytest.fixture
def worker(busy: Harness) -> Iterator[Client]:
    busy.control()
    c = busy.client()
    yield c
    c.close()


def test_a_long_processing_run_does_not_freeze_the_window(busy: Harness, worker: Client) -> None:
    """An in-memory input cannot go to a background worker, so the run stays in QGIS: on a
    task, as the Processing toolbox runs it, while the call waits in an event loop."""
    blocking, _, waited, _ = _both_ways(busy, lambda: worker.ok("processing.run", _buffer("big")))
    assert _summary(waited) == _summary(blocking)
    assert _summary(waited)["feature_count"] == BIG
    assert waited["change"]["changes"] == ["buf: layer added"]


def test_drawing_a_map_does_not_freeze_the_window(busy: Harness, worker: Client) -> None:
    args = {"layers": ["big"], "width": 2000, "height": 2000}
    blocking, _, waited, _ = _both_ways(busy, lambda: worker.ok("map.render", args))
    assert waited["images"][0]["data"] == blocking["images"][0]["data"]  # the same picture
    assert waited["data"] == blocking["data"]


def test_exporting_a_layer_does_not_freeze_the_window(busy: Harness, worker: Client) -> None:
    out = busy.root / "tmp"
    paths = iter([str(out / "waited.gpkg"), str(out / "blocking.gpkg")])
    blocking, _, waited, _ = _both_ways(
        busy, lambda: worker.ok("layers.export", {"layer": "big", "path": next(paths)})
    )
    assert waited["data"]["features"] == blocking["data"]["features"] == BIG
    assert waited["data"]["crs"] == blocking["data"]["crs"] == "EPSG:32644"


def test_a_3d_view_does_not_freeze_the_window(busy: Harness, worker: Client) -> None:
    """Audit: map.render_3d froze the window while it copied in-memory layers for the child
    process and then while the child rendered."""
    import numpy as np
    from osgeo import gdal, osr

    path = busy.root / "tmp" / "hill.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(path), 200, 200, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([500000, 50, 0, 3010000, 0, -50])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    rows, cols = np.mgrid[0:200, 0:200]
    ds.GetRasterBand(1).WriteArray((1000 + 4 * cols + 200 * np.sin(rows / 30)).astype("float32"))
    ds = None
    worker.ok("layers.add", {"source": str(path), "name": "hill"})
    args = {"dem": "hill", "layers": ["big", "hill"], "width": 320, "height": 240,
            "timeout": 240}  # fmt: skip

    def render() -> dict[str, Any]:
        res = worker.call("map.render_3d", args)
        if res["is_error"] and _code(res) == "gl_unavailable":  # no OpenGL 3.3 on this computer
            pytest.skip(f"no usable OpenGL here: {res['error']['message']}")
        assert not res["is_error"], res
        return res

    blocking, blocked_ms, waited, _ = _both_ways(busy, render)
    assert blocked_ms > 1000  # the render is long enough to have frozen a blocking window
    for key in ("center_elevation", "distance", "width", "height", "extent"):
        if key in blocking["data"]:
            assert waited["data"][key] == blocking["data"][key], key
    a, b = _image(blocking), _image(waited)
    assert (a.width(), a.height()) == (b.width(), b.height()) == (320, 240)
    assert len({b.pixel(x, y) for x in range(0, 320, 8) for y in range(0, 240, 8)}) > 5


def test_a_slow_web_service_does_not_freeze_the_window(busy: Harness, worker: Client) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    capabilities = (
        b"<WMS_Capabilities><Capability><Layer><Layer><Name>relief</Name>"
        b"<Title>Relief</Title></Layer></Layer></Capability></WMS_Capabilities>"
    )

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(1.2)
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(capabilities)))
            self.end_headers()
            self.wfile.write(capabilities)

        def log_message(self, *_: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        args = {"service": "wms", "url": f"http://127.0.0.1:{httpd.server_address[1]}/ows"}
        blocking, blocked_ms, waited, _ = _both_ways(
            busy, lambda: worker.call("layers.add_web", args)
        )
    finally:
        httpd.shutdown()
    assert blocked_ms > 1000
    assert _code(waited) == _code(blocking) == "invalid_arguments"  # "pick one with layer"
    assert waited["error"] == blocking["error"] and "relief" in waited["error"]["hint"]


def test_a_request_during_a_wait_runs_after_it(busy: Harness, worker: Client) -> None:
    """The waiting call's event loop reads the socket; the other request must stay queued."""
    other = busy.client()
    thread, box = _in_background(lambda: worker.ok("processing.run", _buffer("big", "queued")))
    time.sleep(0.3)
    names = _layer_names(other)  # sent while the buffer runs
    answered = time.monotonic()
    thread.join(60)
    other.close()
    assert answered >= box["at"], "the second call ran underneath the waiting one"
    assert "queued" in names  # it saw the finished run, not a half-done one


def test_the_panel_shows_the_wait_and_cancel_stops_it(busy: Harness, worker: Client) -> None:
    thread, box = _in_background(lambda: worker.call("processing.run", _buffer("big", "never")))
    time.sleep(0.3)
    since = len(busy.lines)
    busy.act("busy", "cancel_call", wait=0)
    assert _line(busy, "BUSY", since) == "BUSY 'native:buffer'"
    assert _line(busy, "CANCEL", since).startswith("CANCEL 1 The AI is running: <b>native:buffer")
    thread.join(60)
    assert _code(box["result"]) == "cancelled"
    assert "the user cancelled it in QGIS" in box["result"]["error"]["message"]
    assert "never" not in _layer_names(worker)
    since = len(busy.lines)
    busy.act("busy", wait=0)
    assert _line(busy, "BUSY", since) == "BUSY ''"  # the panel's row is gone again


def test_the_client_can_cancel_its_running_call(busy: Harness, worker: Client) -> None:
    assert worker.host["cancel"] is True
    msg = {"jsonrpc": "2.0", "id": 500, "method": "tools.call",
           "params": {"name": "processing.run", "arguments": _buffer("big", "never"),
                      "call_id": "slow-1"}}  # fmt: skip
    started = time.monotonic()
    worker.file.write((json.dumps(msg) + "\n").encode())
    worker.file.flush()
    time.sleep(0.3)
    cancel = {"jsonrpc": "2.0", "method": "tools.cancel", "params": {"call_id": "slow-1"}}
    worker.file.write((json.dumps(cancel) + "\n").encode())
    worker.file.flush()
    reply: dict[str, Any] = {}
    while reply.get("id") != 500:  # progress notifications come first
        reply = json.loads(worker.file.readline())
    assert _code(reply["result"]) == "cancelled"
    assert "the AI client cancelled" in reply["result"]["error"]["message"]
    assert time.monotonic() - started < 0.3 + 1.0  # stopped, not run to the end
    assert "never" not in _layer_names(worker)


def test_a_queued_call_can_be_cancelled_before_it_starts(busy: Harness, worker: Client) -> None:
    other = busy.client()
    thread, _box = _in_background(lambda: worker.ok("processing.run", _buffer("big", "first")))
    time.sleep(0.2)
    rename = {"jsonrpc": "2.0", "id": 7, "method": "tools.call",
              "params": {"name": "layers.rename", "call_id": "q-1",
                         "arguments": {"layer": "big", "name": "renamed"}}}  # fmt: skip
    cancel = {"jsonrpc": "2.0", "id": 8, "method": "tools.cancel", "params": {"call_id": "q-1"}}
    other.file.write((json.dumps(rename) + "\n" + json.dumps(cancel) + "\n").encode())
    other.file.flush()
    replies = {r["id"]: r for r in (json.loads(other.file.readline()) for _ in range(2))}
    cancelled_at = time.monotonic()
    thread.join(60)
    assert cancelled_at < _box["at"]  # answered while the first call still ran
    assert replies[8]["result"] == {"cancelled": True}
    assert _code(replies[7]["result"]) == "cancelled"
    assert "big" in _layer_names(other)  # the rename never ran
    other.close()


def test_what_the_user_does_during_a_wait_stays_theirs(busy: Harness, worker: Client) -> None:
    """The user adds a layer while the call waits: the call's change must not include it (a
    revert would delete the user's layer), and the agent is told about it."""
    thread, box = _in_background(lambda: worker.ok("processing.run", _buffer("big", "mine")))
    time.sleep(0.2)
    busy.control(actions=[{"id": "during-wait", "do": "add_layer", "name": "users own"}])
    thread.join(60)
    assert box["result"]["change"]["changes"] == ["mine: layer added"]
    after = worker.ok("workspace.context")
    names = [lyr["name"] for lyr in after["data"]["layers"]]
    assert "users own" in names and "mine" in names
    notes = after.get("user_activity") or []
    assert any("users own" in note for note in notes), notes  # the agent is told
    assert not any("mine" in note for note in notes), notes  # but not about its own layer
    worker.ok("changes.revert", {"change_id": box["result"]["change"]["id"]})
    names = _layer_names(worker)
    assert "users own" in names and "mine" not in names


def test_removing_the_input_layer_during_a_run_is_a_clear_error(
    busy: Harness, worker: Client
) -> None:
    _random_points(worker, "doomed")
    thread, box = _in_background(lambda: worker.call("processing.run", _buffer("doomed", "x")))
    time.sleep(0.3)
    busy.control(actions=[{"id": "rm-doomed", "do": "remove_layer", "name": "doomed"}])
    thread.join(60)
    assert _code(box["result"]) == "layer_removed", box["result"]
    assert "'doomed'" in box["result"]["error"]["message"]
    names = _layer_names(worker)  # QGIS goes on, and the user's removal was not undone
    assert "doomed" not in names and "x" not in names and "big" in names
    assert "Traceback" not in (busy.root / "stderr.txt").read_text()


def test_connecting_a_client_does_not_freeze_the_window(busy: Harness, tmp_path: Path) -> None:
    """Audit: Connect ran ``mcp-for-qgis install`` with subprocess.run on the GUI thread."""
    if os.name == "nt":  # a batch file; ping is the sleep that needs no console
        fake = tmp_path / "mcp_for_qgis.cmd"
        sleep = r'@"%SystemRoot%\System32\ping.exe" -n 3 127.0.0.1 >nul'
        fake.write_text(f"@echo args: %*\n{sleep}\n@echo Added mcp-for-qgis-desktop\n")
    else:
        fake = tmp_path / "mcp-for-qgis"
        fake.write_text(
            "#!/bin/sh\necho \"args: $*\"\nsleep 1.5\necho 'Added mcp-for-qgis-desktop'\n"
        )
        fake.chmod(0o755)
    busy.send("ticks reset")
    time.sleep(0.3)
    started = time.monotonic()
    since = len(busy.lines)
    busy.send(f"connect {fake}")
    assert _line(busy, "CONNECT started", since) == "CONNECT started 1"  # run() came back
    done = json.loads(_line(busy, "CONNECT done", since)[len("CONNECT done ") :])
    assert time.monotonic() - started > 1.4
    frozen = int(_say(busy, "ticks", "TICKS").split()[1])
    # The command sleeps 1.5 s; a blocked window would freeze for all of it.
    assert frozen < 700, f"the window froze for {frozen} ms"
    assert done["output"].startswith("Connected.") and done["progress"] is False
    assert "args: install --client claude-code --desktop --scope user" in done["output"]
    assert "Added mcp-for-qgis-desktop" in done["output"]
    # Cancel stops the command.
    since = len(busy.lines)
    busy.send(f"connect {fake}")
    _line(busy, "CONNECT started", since)
    time.sleep(0.3)
    started = time.monotonic()
    busy.send("connect cancel")
    done = json.loads(_line(busy, "CONNECT done", since)[len("CONNECT done ") :])
    assert done["output"].startswith("Cancelled.") and time.monotonic() - started < 1.0
    assert "Added mcp-for-qgis-desktop" not in done["output"]


def test_closing_the_project_during_a_run_is_a_clear_error(busy: Harness, worker: Client) -> None:
    """Last of the 'busy' tests: the user's File > New empties the project."""
    thread, box = _in_background(lambda: worker.call("processing.run", _buffer("big", "x")))
    time.sleep(0.3)
    busy.control(actions=[{"id": "file-new", "do": "new_project"}])
    thread.join(60)
    assert _code(box["result"]) == "project_closed", box["result"]
    assert _layer_names(worker) == []
    assert "Traceback" not in (busy.root / "stderr.txt").read_text()
