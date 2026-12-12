# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""QGIS Desktop live mode, end to end: the real plugin in a GUI QGIS, driven over its socket.

The harness (``desktop_harness.py``) runs the plugin in its own process with a real map canvas,
message bar and approval dialog; the "user" is scripted through a control file (dialog answers,
mouse clicks on the canvas, user actions). These tests talk to it exactly as the Orogen server
does: NDJSON over 127.0.0.1 after a token handshake.
"""

from __future__ import annotations

import base64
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
            "OROGEN_DESKTOP_DIR": str(self.desk),
            "HARNESS_PROFILE": str(root / "profile"),
            "HARNESS_CONTROL": str(self.control_path),
            "HARNESS_SETTINGS": json.dumps(settings or {}),
            "PYTHONNOUSERSITE": "1",
            "QT_QPA_PLATFORM": "offscreen",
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
    """The Orogen server's side of the socket, minus asyncio."""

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
    assert times["context"] >= times["ask"]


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
        with pytest.raises(ConnectionRefusedError):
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
        with pytest.raises(ConnectionRefusedError):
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
