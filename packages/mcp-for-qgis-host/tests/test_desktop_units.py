# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Desktop live mode pieces that need no GUI: policy merging, settings, activity notes."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mcp_for_qgis_host.desktop.activity import MAX_NOTES, UserActivity
from mcp_for_qgis_host.desktop.settings import Settings
from mcp_for_qgis_host.policy import HostPolicy

pytestmark = pytest.mark.qgis


def test_merge_keeps_the_stricter_rules(tmp_path: Path) -> None:
    data, sub, other = tmp_path / "data", tmp_path / "data" / "out", tmp_path / "other"
    for d in (data, sub, other):
        d.mkdir(parents=True, exist_ok=True)
    plugin = HostPolicy(protected_layers=("dem",), write_roots=(str(data),), python=True)
    server = HostPolicy(protected_layers=("roads",), write_roots=(str(sub), str(other)),
                        python=False, network=False)  # fmt: skip
    merged = plugin.merge(server)
    assert merged.protected_layers == ("dem", "roads")
    assert merged.write_roots == (str(sub),)  # inside both; 'other' only one side allows
    assert merged.python is False and merged.network is False
    assert HostPolicy().merge(server).write_roots == server.write_roots
    assert plugin.merge(HostPolicy()).write_roots == plugin.write_roots
    nothing = plugin.merge(HostPolicy(write_roots=(str(other),)))
    assert nothing.write_roots == ()  # disjoint: nothing writable (fails closed)


def test_settings_policy_and_blocked_patterns() -> None:
    s = Settings(protected_layers="dem\n roads\nparcels", allowed_folders="",
                 blocked_tools="layers_remove\nstyle.*\n", allow_python=True)  # fmt: skip
    policy = s.policy()
    assert policy.protected_layers == ("dem", "roads", "parcels")
    assert policy.write_roots is None and policy.python is True
    assert s.blocked("layers.remove") == "layers_remove"
    assert s.blocked("style.vector") == "style.*"
    assert s.blocked("style_raster") == "style.*"
    assert s.blocked("layers.add") is None


def test_activity_notes_coalesce_and_skip_agent_changes() -> None:
    activity = UserActivity(iface=None)
    for count in (1, 2, 5):
        activity.note("selection:a", f"selected {count} feature(s) in 'a'")
    activity.note("view", "moved the map")
    activity.agent_running = True
    activity.note("selection:a", "selected 9 feature(s) in 'a'")  # the agent did this
    activity.agent_running = False
    assert activity.take() == ["selected 5 feature(s) in 'a'", "moved the map"]
    assert activity.take() == []
    activity.note("view", "moved the map to A")
    activity.note("view", "moved the map to B")
    assert [t for _, t in activity.history][-1:] == ["moved the map to B"]
    assert sum(1 for _, t in activity.history if t.startswith("moved the map to")) == 1
    activity.take()
    for i in range(MAX_NOTES + 10):
        activity.note(f"k{i}", f"note {i}")
    notes = activity.pending()
    assert len(notes) == MAX_NOTES and notes[-1] == f"note {MAX_NOTES + 9}"


def test_changes_panel_shows_local_time_and_what_changed() -> None:
    """Real Desktop run: the Changes tab showed UTC times and an empty "What" column."""
    from datetime import datetime, timezone

    from mcp_for_qgis_host.desktop.dock import change_cells

    when = datetime(2026, 12, 11, 3, 2, 56, tzinfo=timezone.utc)
    row = {"id": "c4", "time": when.isoformat(), "tool": "style.vector",
           "changes": ["parcels: style changed", "x" * 300], "status": "applied"}  # fmt: skip
    cells = change_cells(row)
    assert cells[0] == "c4" and cells[2] == "style_vector" and cells[4] == "applied"
    assert cells[1] == when.astimezone().strftime("%H:%M:%S")
    assert cells[3].startswith("parcels: style changed; x") and len(cells[3]) == 200


def test_settings_lists_are_one_entry_per_line() -> None:
    """Audit: a comma split "Roads, major" into two patterns and a folder path into two."""
    s = Settings(protected_layers="Roads, major\nparcels",
                 allowed_folders="/data/Smith, John/out\n", blocked_tools="style.*")  # fmt: skip
    policy = s.policy()
    assert policy.protected_layers == ("Roads, major", "parcels")
    assert policy.write_roots == ("/data/Smith, John/out",)
    assert s.blocked("style.vector") == "style.*"


def test_settings_saved_with_commas_keep_their_meaning(qgis_app: Any) -> None:
    """Lists stored by an older plugin were split on commas: they still are, once."""
    from qgis.core import QgsSettings

    store = QgsSettings()
    store.remove("mcp-for-qgis")
    try:
        store.setValue("mcp-for-qgis/protected_layers", "dem, roads")
        store.setValue("mcp-for-qgis/blocked_tools", "python_*,layers_remove")
        old = Settings.load()
        assert old.policy().protected_layers == ("dem", "roads")
        assert old.blocked("layers.remove") == "layers_remove"
        old.protected_layers += "\nRoads, major"  # typed in the panel now: one line, one entry
        old.save()
        new = Settings.load()
        assert new.policy().protected_layers == ("dem", "roads", "Roads, major")
    finally:
        store.remove("mcp-for-qgis")


def _edit_layer(count: int) -> Any:
    from qgis.core import QgsFeature, QgsVectorLayer

    layer = QgsVectorLayer("Point?crs=EPSG:4326&field=v:integer", "pts", "memory")
    feats = [QgsFeature(layer.fields()) for _ in range(count)]
    for feat in feats:
        feat.setAttributes([0])
    assert layer.dataProvider().addFeatures(feats)[0]
    return layer


def test_watching_edits_does_not_slow_them_down(qgis_app: Any) -> None:
    """Audit: each change copied the whole edit buffer: 8,000 edits took 10.9 s, not 0.01 s."""
    layer = _edit_layer(8000)
    fids = [f.id() for f in layer.getFeatures()]
    activity = UserActivity(iface=None)
    activity._watch(layer)
    assert layer.startEditing()
    started = time.perf_counter()
    for fid in fids:
        layer.changeAttributeValue(fid, 0, 1)
    seconds = time.perf_counter() - started
    assert seconds < 2.0, f"{seconds:.1f} s for {len(fids)} edits"  # generous: about 0.1 s
    assert activity.take() == [
        "has unsaved edits in 'pts' (0 added, 8000 changed, 0 deleted)"
    ]  # counted once, when the notes are read
    assert activity.take() == []
    layer.rollBack()
    activity._unwatch(layer.id())


def test_edit_notes_keep_their_order_and_skip_the_agent(qgis_app: Any) -> None:
    layer = _edit_layer(3)
    fids = [f.id() for f in layer.getFeatures()]
    activity = UserActivity(iface=None)
    activity._watch(layer)
    layer.startEditing()
    layer.changeAttributeValue(fids[0], 0, 5)
    layer.deleteFeature(fids[1])
    assert activity.pending() == ["has unsaved edits in 'pts' (0 added, 1 changed, 1 deleted)"]
    assert layer.commitChanges()
    assert activity.take() == ["saved edits to 'pts'"]  # the save is the last word
    activity.agent_running = True  # the agent's own edits are not the user's
    layer.startEditing()
    layer.changeAttributeValue(fids[0], 0, 6)
    activity.agent_running = False
    assert activity.take() == []
    layer.changeAttributeValue(fids[2], 0, 7)  # the user goes on in the same edit session
    assert activity.take() == ["has unsaved edits in 'pts' (0 added, 2 changed, 0 deleted)"]
    layer.changeAttributeValue(fids[2], 0, 8)
    activity._unwatch(layer.id())  # the layer goes: its edits are counted before it does
    assert activity.take() == ["has unsaved edits in 'pts' (0 added, 2 changed, 0 deleted)"]
    layer.rollBack()


def test_status_line_escapes_names() -> None:
    """Audit: client and instance names went into the rich-text label as markup."""
    from mcp_for_qgis_host.desktop.dock import status_html

    client = SimpleNamespace(client="<img src=x> & co", authenticated=True)
    server = SimpleNamespace(listening=True, paused=False, port=5000, error="",
                             instance_name="<b>lab</b>", connections=[client])  # fmt: skip
    html = status_html(server)
    assert "&lt;img src=x&gt; &amp; co" in html and "<img" not in html
    assert "&lt;b&gt;lab&lt;/b&gt;" in html and "<b>lab</b>" not in html
    stopped = SimpleNamespace(listening=False, paused=False, port=0, instance_name="x",
                              error="port <5000> in use", connections=[])  # fmt: skip
    assert "port &lt;5000&gt; in use" in status_html(stopped)


def test_plugin_install_enables_it_for_qgis_3_and_4(tmp_path: Path) -> None:
    """Real QGIS 4 run: the dev install enabled the plugin in QGIS3.ini, which QGIS 4 ignores."""
    import importlib.util

    script = Path(__file__).parents[1] / "qgis_plugin" / "build_plugin.py"
    spec = importlib.util.spec_from_file_location("build_plugin", script)
    assert spec is not None and spec.loader is not None
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)

    def names(profile: Path) -> list[str]:
        return [p.name for p in build.settings_files(profile)]

    assert names(tmp_path / "QGIS" / "QGIS4" / "profiles" / "default") == ["QGIS4.ini"]
    assert names(tmp_path / "QGIS" / "QGIS3" / "profiles" / "default") == ["QGIS3.ini"]
    fresh = tmp_path / "anywhere"  # cannot tell the version: both
    assert names(fresh) == ["QGIS3.ini", "QGIS4.ini"]
    (fresh / "QGIS").mkdir(parents=True)
    (fresh / "QGIS" / "QGIS4.ini").write_text("[PythonPlugins]\nother=true\n")
    assert names(fresh) == ["QGIS4.ini"]  # the file QGIS wrote says which one it is

    folder = build.install(fresh, link=True)  # a junction on Windows without Developer Mode
    assert (folder / "lib" / "mcp_for_qgis_host" / "__init__.py").is_file()
    assert (folder / "lib" / "mcp_for_qgis_protocol" / "__init__.py").is_file()
    text = (fresh / "QGIS" / "QGIS4.ini").read_text()
    assert "mcp_for_qgis_desktop=true" in text and "other=true" in text
    build.install(fresh, link=True)  # again: replaces the links, never what they point at
    assert (Path(__file__).parents[1] / "src" / "mcp_for_qgis_host" / "__init__.py").is_file()
    assert (fresh / "QGIS" / "QGIS4.ini").read_text().count("mcp_for_qgis_desktop=true") == 1
