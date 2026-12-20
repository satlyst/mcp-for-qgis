# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Waiting in an event loop instead of blocking the thread QGIS's window lives on.

Here the tools run in this process, with ``waiting`` enabled as the QGIS Desktop plugin
enables it, and a Qt timer plays the GUI: if it keeps ticking during a long call, the window
would have kept painting. The same calls through a real QGIS window are in
``test_desktop_live.py``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from mcp_for_qgis_protocol import ToolError

pytestmark = pytest.mark.qgis

POINTS = 60_000


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def err(result: dict[str, Any], code: str) -> dict[str, Any]:
    assert result["is_error"] is True, result
    assert result["error"]["code"] == code, result
    return dict(result["error"])


class Heartbeat:
    """A 10 ms timer on this thread: the longest gap between ticks is how long it was held."""

    def __init__(self) -> None:
        from qgis.PyQt.QtCore import QTimer

        self.timer = QTimer()
        self.timer.timeout.connect(self._tick)
        self.worst = 0.0
        self.ticks = 0
        self.last = time.monotonic()

    def _tick(self) -> None:
        now = time.monotonic()
        self.worst = max(self.worst, now - self.last)
        self.last = now
        self.ticks += 1

    def __enter__(self) -> Heartbeat:
        self.worst, self.ticks, self.last = 0.0, 0, time.monotonic()
        self.timer.start(10)
        return self

    def __exit__(self, *_: object) -> None:
        self._tick()
        self.timer.stop()


def later(ms: int, action: Callable[[], Any]) -> None:
    """Do ``action`` from the event loop, as the user would while a call waits."""
    from qgis.PyQt.QtCore import QTimer

    QTimer.singleShot(ms, action)


@pytest.fixture
def responsive(qgis_app: Any) -> Iterator[None]:
    from mcp_for_qgis_host import waiting

    waiting.enable()
    yield
    waiting.disable()


@pytest.fixture
def points(project: Any, registry: Any) -> Any:
    """A memory layer big enough that buffering or drawing it takes a noticeable time."""
    made = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "native:randompointsinextent",
                "parameters": {
                    "EXTENT": "500000,510000,3000000,3010000 [EPSG:32644]",
                    "POINTS_NUMBER": POINTS,
                    "TARGET_CRS": "EPSG:32644",
                    "OUTPUT": "memory:",
                },
                "output_names": {"OUTPUT": "pts"},
            },
        )
    )
    assert made["data"]["outputs"][0]["feature_count"] == POINTS
    return project.mapLayersByName("pts")[0]


BUFFER = {
    "algorithm": "native:buffer",
    "parameters": {"INPUT": "pts", "DISTANCE": 15, "OUTPUT": "memory:"},
    "output_names": {"OUTPUT": "buf"},
}


def measured(result: dict[str, Any]) -> dict[str, Any]:
    """An output summary without what differs between two runs of the same thing."""
    out = dict(result["data"]["outputs"][0])
    for key in ("layer_id", "layer_name", "value"):
        out.pop(key, None)
    return out


# --------------------------------------------------------------------------- the default


def test_without_an_event_loop_work_runs_where_it_is_called(qgis_app: Any) -> None:
    from mcp_for_qgis_host import waiting

    assert not waiting.responsive()  # headless hosts block, as before
    assert waiting.in_thread("x", threading.current_thread) is threading.main_thread()
    assert waiting.active() is None and not waiting.cancel_active("nothing to cancel")


def test_work_on_a_thread_keeps_this_thread_free(responsive: None) -> None:
    from mcp_for_qgis_host import waiting

    with Heartbeat() as beat:
        where = waiting.in_thread("a sleep", lambda: (time.sleep(0.5), threading.get_ident())[1])
    assert where != threading.get_ident()
    assert beat.worst < 0.2 and beat.ticks > 20
    with pytest.raises(ZeroDivisionError):  # the work's own error comes back as it is
        waiting.in_thread("a bad sum", lambda: 1 // 0)


def test_a_cancelled_download_returns_at_once(responsive: None) -> None:
    from mcp_for_qgis_host import waiting

    later(100, lambda: waiting.cancel_active("the user cancelled it in QGIS"))
    started = time.monotonic()
    with pytest.raises(ToolError) as caught:
        waiting.in_thread("the download", lambda: time.sleep(3), abandon=True)
    assert caught.value.code == "cancelled" and "the user cancelled" in caught.value.message
    assert time.monotonic() - started < 1.5  # did not wait for the socket


# --------------------------------------------------------------------------- Processing


def test_processing_waits_without_holding_the_gui_and_gives_the_same_result(
    registry: Any, project: Any, points: Any
) -> None:
    from mcp_for_qgis_host import waiting

    with Heartbeat() as blocked:
        blocking = ok(registry.call("processing.run", dict(BUFFER)))
    if blocked.worst <= 0.25:
        pytest.skip("this machine is too fast to show the freeze")
    waiting.enable()
    try:
        with Heartbeat() as beat:
            waited = ok(registry.call("processing.run", dict(BUFFER)))
    finally:
        waiting.disable()
    assert beat.worst < max(0.2, blocked.worst / 3), (
        f"the GUI thread was held for {beat.worst * 1000:.0f} ms"
    )
    assert measured(waited) == measured(blocking)
    assert measured(waited)["feature_count"] == POINTS
    assert len(project.mapLayersByName("buf")) + len(project.mapLayersByName("buf_2")) == 2
    assert waited["change"]["changes"] == ["buf_2: layer added"]
    assert blocking["change"]["changes"] == ["buf: layer added"]


def test_spatial_join_waits_too(registry: Any, project: Any, points: Any, responsive: None) -> None:
    grid = {
        "algorithm": "native:creategrid",
        "parameters": {"TYPE": "Rectangle (Polygon)", "HSPACING": 1000, "VSPACING": 1000,
                       "EXTENT": "500000,510000,3000000,3010000 [EPSG:32644]",
                       "CRS": "EPSG:32644", "OUTPUT": "memory:"},
        "output_names": {"OUTPUT": "cells"},
    }  # fmt: skip
    ok(registry.call("processing.run", grid))
    join = {"layer": "pts", "join_layer": "cells", "method": "first"}
    with Heartbeat() as beat:
        joined = ok(registry.call("fields.spatial_join", join))
    # No blocking run to compare with (the join changes the layer), so a loose fixed bound.
    assert beat.worst < 0.5, f"the GUI thread was held for {beat.worst * 1000:.0f} ms"
    assert joined["data"]["joined"] == POINTS


def test_a_layer_removed_during_the_run_is_a_clear_error(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    from qgis.PyQt import sip

    layer_id = points.id()
    logged = len(ok(registry.call("changes.list", {}))["data"]["changes"])
    later(100, lambda: project.removeMapLayer(layer_id))
    error = err(registry.call("processing.run", dict(BUFFER)), "layer_removed")
    assert "'pts'" in error["message"] and error["details"]["layers"] == ["pts"]
    # The user's removal stands: the failed call is not "rolled back" by restoring the layer.
    assert project.mapLayersByName("pts") == [] and project.mapLayersByName("buf") == []
    assert not sip.isdeleted(points)  # kept alive for the thread that was reading it
    from qgis.core import QgsApplication

    QgsApplication.processEvents()
    QgsApplication.sendPostedEvents(None, 52)  # DeferredDelete, as the event loop does
    assert sip.isdeleted(points)  # and let go once the call is over
    # ... and nothing of it is in the changes log as the agent's doing.
    assert len(ok(registry.call("changes.list", {}))["data"]["changes"]) == logged


def test_closing_the_project_during_the_run_is_a_clear_error(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    later(100, project.clear)
    error = err(registry.call("processing.run", dict(BUFFER)), "project_closed")
    assert "closed or replaced" in error["message"]
    assert project.mapLayers() == {}


def test_cancel_stops_the_run_and_adds_nothing(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    from mcp_for_qgis_host import waiting

    seen: list[str] = []

    def cancel() -> None:
        wait = waiting.active()
        seen.append(wait.label if wait is not None and wait.cancellable else "")
        waiting.cancel_active("the user cancelled it in QGIS")

    later(100, cancel)
    started = time.monotonic()
    error = err(registry.call("processing.run", dict(BUFFER)), "cancelled")
    assert seen == ["native:buffer"]
    assert "the user cancelled it in QGIS" in error["message"]
    assert project.mapLayersByName("buf") == []
    assert time.monotonic() - started < 2.0
    assert waiting.active() is None


def test_cancel_from_the_qgis_task_manager(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    from qgis.core import QgsApplication

    later(100, QgsApplication.taskManager().cancelAll)
    err(registry.call("processing.run", dict(BUFFER)), "cancelled")
    assert project.mapLayersByName("buf") == []


def test_what_the_user_does_during_a_wait_is_not_the_agents_change(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    """The journal diffs the project before and after a call. A layer the user adds while the
    call waits must not be logged as the call's, or reverting the call would remove it."""
    from qgis.core import QgsVectorLayer

    def user_adds() -> None:
        project.addMapLayer(QgsVectorLayer("Point?crs=EPSG:32644", "the user's", "memory"))

    later(100, user_adds)
    done = ok(registry.call("processing.run", dict(BUFFER)))
    assert done["change"]["changes"] == ["buf: layer added"]
    ok(registry.call("changes.revert", {"change_id": done["change"]["id"]}))
    assert project.mapLayersByName("buf") == []
    assert len(project.mapLayersByName("the user's")) == 1


def test_an_algorithm_that_refuses_to_start_fails_as_before(
    registry: Any, project: Any, points: Any
) -> None:
    from mcp_for_qgis_host import waiting

    bad = {
        "algorithm": "native:extractbyexpression",
        "parameters": {"INPUT": "pts", "EXPRESSION": '"no_such_field" >', "OUTPUT": "memory:"},
    }
    blocking = registry.call("processing.run", dict(bad))
    waiting.enable()
    try:
        waited = registry.call("processing.run", dict(bad))
    finally:
        waiting.disable()
    assert waited["is_error"] and blocking["is_error"]
    assert waited["error"]["code"] == blocking["error"]["code"] != "cancelled"


# --------------------------------------------------------------------------- renders, files


def test_map_render_waits_and_draws_the_same_image(
    registry: Any, project: Any, points: Any
) -> None:
    from mcp_for_qgis_host import waiting

    args = {"layers": ["pts"], "width": 1400, "height": 1400}
    with Heartbeat() as blocked:
        blocking = ok(registry.call("map.render", dict(args)))
    if blocked.worst <= 0.25:
        pytest.skip("this machine is too fast to show the freeze")
    waiting.enable()
    try:
        with Heartbeat() as beat:
            waited = ok(registry.call("map.render", dict(args)))
    finally:
        waiting.disable()
    assert beat.worst < max(0.2, blocked.worst / 3), (
        f"the GUI thread was held for {beat.worst * 1000:.0f} ms"
    )
    assert waited["images"][0]["data"] == blocking["images"][0]["data"]
    assert waited["data"] == blocking["data"]


def test_a_layer_removed_during_a_render_is_a_clear_error(
    registry: Any, project: Any, points: Any, responsive: None
) -> None:
    later(30, lambda: project.removeMapLayer(points.id()))
    args = {"layers": ["pts"], "width": 1400, "height": 1400}
    err(registry.call("map.render", args), "layer_removed")


def test_export_waits_and_writes_the_same_file(
    registry: Any, project: Any, points: Any, tmp_path: Any
) -> None:
    from mcp_for_qgis_host import waiting

    first, second = ({"layer": "pts", "path": str(tmp_path / f"{n}.gpkg")} for n in "ab")
    with Heartbeat() as blocked:
        blocking = ok(registry.call("layers.export", first))
    if blocked.worst <= 0.25:
        pytest.skip("this machine is too fast to show the freeze")
    waiting.enable()
    try:
        with Heartbeat() as beat:
            waited = ok(registry.call("layers.export", second))
    finally:
        waiting.disable()
    assert beat.worst < max(0.2, blocked.worst / 3), (
        f"the GUI thread was held for {beat.worst * 1000:.0f} ms"
    )
    a, b = blocking["data"], waited["data"]
    assert a["features"] == b["features"] == POINTS and a["crs"] == b["crs"]
    assert abs(a["size_bytes"] - b["size_bytes"]) < 4096  # same content; GPKG stamps differ
