# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Desktop live mode pieces that need no GUI: policy merging, settings, activity notes."""

from __future__ import annotations

from pathlib import Path

import pytest

from orogen_qgis.desktop.activity import MAX_NOTES, UserActivity
from orogen_qgis.desktop.settings import Settings
from orogen_qgis.policy import HostPolicy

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
    s = Settings(protected_layers="dem, roads\nparcels", allowed_folders="",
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
