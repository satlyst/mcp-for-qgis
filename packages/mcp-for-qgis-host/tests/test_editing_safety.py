# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Phase 8 on real QGIS: feature editing, edit sessions, the changes log, rollback, policy, python.

Every behaviour asserted here was first observed in probes (docs/research/editing-safety-
research.md); the numbers (transformed coordinates, rounding) are checked against QGIS itself.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest


def symlink_or_skip(link: Path, target: Any) -> None:
    """Make a symbolic link; skip the test where the user may not (Windows without the
    Developer Mode setting or an elevated shell)."""
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"cannot create symbolic links here: {exc}")


@pytest.fixture
def host_policy() -> Iterator[Any]:
    """Set the host policy for one test; restored afterwards."""
    from mcp_for_qgis_host import policy

    before = policy.current()
    yield policy
    policy.set_current(before)


def call(registry: Any, tool: str, **args: Any) -> dict[str, Any]:
    return registry.call(tool, args)


def ok(registry: Any, tool: str, **args: Any) -> dict[str, Any]:
    result = registry.call(tool, args)
    assert not result["is_error"], result
    return result


def err(registry: Any, tool: str, **args: Any) -> dict[str, Any]:
    result = registry.call(tool, args)
    assert result["is_error"], result
    return result["error"]


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result.get("warnings", [])}


def features(registry: Any, layer: str) -> list[dict[str, Any]]:
    page = ok(registry, "layers.features", layer=layer, geometry="wkt")["data"]
    return [{**f["attributes"], "_fid": f["fid"], "_wkt": f["geometry"]} for f in page["features"]]


def last_change(registry: Any) -> dict[str, Any]:
    return ok(registry, "changes.list", limit=1)["data"]["changes"][0]


def make_sites(registry: Any, tmp_path: Path) -> str:
    ok(registry, "layers.create", name="sites", geometry="point", crs="EPSG:32633",
       path=str(tmp_path / "sites.gpkg"),
       fields=[{"name": "name", "type": "string", "length": 10}, {"name": "h", "type": "integer"},
               {"name": "v", "type": "double"}])  # fmt: skip
    return "sites"


# --------------------------------------------------------------------------- feature editing


def test_layers_create(project: Any, registry: Any, tmp_path: Path) -> None:
    mem = ok(registry, "layers.create", name="scratch", geometry="multipolygon", crs="EPSG:3857",
             fields=[{"name": "k", "type": "integer"}], z=True)  # fmt: skip
    assert mem["data"]["provider"] == "memory" and "memory_layer" in codes(mem)
    assert mem["data"]["geometry_type"] == "MultiPolygonZ"
    gpkg = ok(registry, "layers.create", name="t", geometry="none", path=str(tmp_path / "t.gpkg"))
    assert gpkg["data"]["provider"] == "ogr" and gpkg["data"]["fields"][0]["name"] == "fid"
    assert err(registry, "layers.create", name="x", geometry="point",
               path=str(tmp_path / "t.gpkg"))["code"] == "already_exists"  # fmt: skip
    assert err(registry, "layers.create", name="x", geometry="point", path=str(tmp_path / "x.shp"),
               )["code"] == "invalid_arguments"  # fmt: skip


def test_add_checks_values_and_geometries(project: Any, registry: Any, tmp_path: Path) -> None:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
    )

    layer = make_sites(registry, tmp_path)
    added = ok(registry, "features.add", layer=layer, features=[
        {"attributes": {"name": "a", "h": 1, "v": 0.5}, "geometry": "POINT (500000 4649776)"},
        {"attributes": {"name": "b", "h": 2},
         "geometry": {"type": "Point", "coordinates": [15, 42]}},
        {"attributes": {"NAME": "c"}, "geometry": "SRID=4326;POINT (15.1 42.1)"},
    ])  # fmt: skip
    assert added["data"]["fids"] == [1, 2, 3] and added["data"]["saved"]
    assert {"geojson_wgs84", "field_matched"} <= codes(added)
    assert added["change"]["revertable"]
    rows = {r["name"]: r for r in features(registry, layer)}
    expected = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"), QgsCoordinateReferenceSystem("EPSG:32633"),
        QgsProject.instance(),
    ).transform(QgsPointXY(15.1, 42.1))  # fmt: skip
    x, y = (float(v) for v in rows["c"]["_wkt"][len("Point (") : -1].split())
    assert abs(x - expected.x()) < 0.01 and abs(y - expected.y()) < 0.01

    def refused(feature: dict[str, Any], **kw: Any) -> str:
        return str(err(registry, "features.add", layer=layer, features=[feature], **kw)["code"])

    assert refused({"attributes": {"h": 2.7}, "geometry": "POINT (1 2)"}) == "invalid_value"
    assert (
        refused({"attributes": {"name": "elevenchars"}, "geometry": "POINT (1 2)"})
        == "invalid_value"
    )
    assert refused({"attributes": {"h": 2**40}, "geometry": "POINT (1 2)"}) == "invalid_value"
    assert refused({"attributes": {"fid": 9}, "geometry": "POINT (1 2)"}) == "invalid_arguments"
    assert refused({"attributes": {"nope": 1}, "geometry": "POINT (1 2)"}) == "not_found"
    assert refused({"geometry": "LINESTRING (0 0, 1 1)"}) == "geometry_type_mismatch"
    assert (
        refused({"geometry": {"type": "Point", "coordinates": [500000, 4649776]}}) == "crs_mismatch"
    )
    assert refused({"geometry": "POINT (1)"}) == "invalid_geometry"
    assert refused({"geometry": "MULTIPOINT ((1 1), (2 2))"}) == "geometry_type_mismatch"
    # All or nothing: one bad feature means none is added.
    assert err(registry, "features.add", layer=layer, features=[
        {"geometry": "POINT (1 1)"}, {"attributes": {"h": "x"}, "geometry": "POINT (1 1)"},
    ])["code"] == "invalid_value"  # fmt: skip
    assert len(features(registry, layer)) == 3
    one_part = ok(registry, "features.add", layer=layer, features=[
        {"geometry": "MULTIPOINT ((500 500))"}, {"geometry": "POINT Z (1 1 5)"},
    ])  # fmt: skip
    assert {"made_single", "z_dropped"} <= codes(one_part)


def test_invalid_polygons(project: Any, registry: Any) -> None:
    ok(registry, "layers.create", name="poly", geometry="multipolygon", crs="EPSG:3857")
    bowtie = "POLYGON ((0 0, 1 1, 1 0, 0 1, 0 0))"
    error = err(registry, "features.add", layer="poly", features=[{"geometry": bowtie}])
    assert error["code"] == "invalid_geometry" and "intersect" in error["message"]
    kept = ok(registry, "features.add", layer="poly", features=[{"geometry": bowtie}],
              allow_invalid=True)  # fmt: skip
    assert {"invalid_geometry", "made_multi"} <= codes(kept)


def test_update_and_delete(project: Any, registry: Any, tmp_path: Path) -> None:
    layer = make_sites(registry, tmp_path)
    ok(registry, "features.add", layer=layer, features=[
        {"attributes": {"name": n, "h": i}, "geometry": f"POINT ({i} {i})"}
        for i, n in enumerate("abc")
    ])  # fmt: skip
    preview = ok(registry, "features.update", layer=layer, filter='"h" >= 1', set={"v": 9.5},
                 dry_run=True)["data"]  # fmt: skip
    assert preview["dry_run"] and preview["count"] == 2
    assert {r["v"] for r in features(registry, layer)} == {None}  # nothing written
    done = ok(registry, "features.update", layer=layer, filter='"h" >= 1', set={"v": 9.5})
    assert done["data"]["changes"][0]["attributes"]["v"] == {"old": None, "new": 9.5}
    ok(registry, "features.update", layer=layer, updates=[
        {"fid": 1, "attributes": {"name": "A"}, "geometry": "POINT (10 10)"},
    ])  # fmt: skip
    rows = {r["_fid"]: r for r in features(registry, layer)}
    assert rows[1]["name"] == "A" and rows[1]["_wkt"] == "Point (10 10)" and rows[2]["v"] == 9.5
    missing = [{"fid": 99, "attributes": {"h": 1}}]
    assert err(registry, "features.update", layer=layer, updates=missing,
               )["code"] == "not_found"  # fmt: skip
    assert err(registry, "features.update", layer=layer, filter="TRUE", set={"h": 1},
               max_features=2)["code"] == "too_many_features"  # fmt: skip
    assert err(registry, "features.delete", layer=layer, filter="TRUE",
               max_features=2)["code"] == "too_many_features"  # fmt: skip
    assert (
        ok(registry, "features.delete", layer=layer, fids=[2], dry_run=True)["data"]["count"] == 1
    )
    ok(registry, "features.delete", layer=layer, filter="\"name\" = 'c'")
    assert [r["_fid"] for r in features(registry, layer)] == [1, 2]


# --------------------------------------------------------------------------- sessions and undo


def test_edit_session_undo_commit(project: Any, registry: Any, tmp_path: Path) -> None:
    layer = make_sites(registry, tmp_path)
    ok(
        registry,
        "features.add",
        layer=layer,
        features=[{"attributes": {"name": "a"}, "geometry": "POINT (0 0)"}],
    )
    ok(registry, "edits.start", layer=layer)
    pending = ok(
        registry,
        "features.add",
        layer=layer,
        features=[{"attributes": {"name": "b"}, "geometry": "POINT (1 1)"}],
    )
    assert not pending["data"]["saved"] and pending["data"]["fids"][0] < 0
    assert "in_edit_session" in codes(pending) and "change" not in pending  # not saved: not logged
    ok(registry, "features.update", layer=layer, updates=[{"fid": 1, "attributes": {"name": "A"}}])
    state = ok(registry, "edits.status")["data"]["sessions"][0]
    assert state["added"] == 1 and state["changed_attributes"] == 1
    assert state["undo"] == ["update 1 features", "add 1 features"]
    undone = ok(registry, "edits.undo", layer=layer)["data"]
    assert undone["steps"] == ["update 1 features"] and undone["state"]["redo"] == [
        "update 1 features"
    ]
    assert err(registry, "edits.undo", layer=layer, steps=5)["code"] == "invalid_arguments"
    saved = ok(registry, "edits.commit", layer=layer)
    assert saved["data"]["saved"]["added"] == 1 and saved["change"]["revertable"]
    assert sorted(r["name"] for r in features(registry, layer)) == ["a", "b"]
    ok(registry, "changes.revert", change_id=saved["change"]["id"])
    assert [r["name"] for r in features(registry, layer)] == ["a"]
    assert err(registry, "edits.commit", layer=layer)["code"] == "not_editing"


# --------------------------------------------------------------------------- changes log


def test_revert_cascade_and_remapped_ids(project: Any, registry: Any) -> None:
    ok(registry, "layers.create", name="mem", geometry="point", crs="EPSG:3857",
       fields=[{"name": "k", "type": "integer"}])  # fmt: skip
    add = ok(registry, "features.add", layer="mem", features=[
        {"attributes": {"k": i}, "geometry": f"POINT ({i} 0)"} for i in range(3)
    ])["change"]["id"]  # fmt: skip
    upd = ok(
        registry, "features.update", layer="mem", updates=[{"fid": 2, "attributes": {"k": 20}}]
    )["change"]["id"]
    dele = ok(registry, "features.delete", layer="mem", fids=[2])["change"]["id"]
    conflict = err(registry, "changes.revert", change_id=add)
    assert conflict["code"] == "conflict" and upd in conflict["message"]
    ok(registry, "changes.revert", change_id=dele)  # feature 2 comes back with a new id (memory)
    rows = {r["k"]: r["_fid"] for r in features(registry, "mem")}
    assert rows[20] not in (1, 2, 3)
    ok(registry, "changes.revert", change_id=upd)  # finds the feature under its new id
    assert sorted(r["k"] for r in features(registry, "mem")) == [0, 1, 2]
    whole = ok(registry, "changes.revert", change_id=add, cascade=True)
    assert features(registry, "mem") == [] and whole["data"]["reverted"][-1] == add
    log = {e["id"]: e for e in ok(registry, "changes.list", limit=50)["data"]["changes"]}
    assert log[add]["status"] == "reverted" and log[add]["reverted_by"]
    assert err(registry, "changes.revert", change_id=add)["code"] == "already_reverted"
    assert err(registry, "changes.revert", change_id="c999999")["code"] == "not_found"


def test_revert_detects_later_edits(project: Any, registry: Any, tmp_path: Path) -> None:
    from qgis.core import QgsProject

    layer = make_sites(registry, tmp_path)
    ok(
        registry,
        "features.add",
        layer=layer,
        features=[{"attributes": {"h": 1}, "geometry": "POINT (0 0)"}],
    )
    change = ok(
        registry, "features.update", layer=layer, updates=[{"fid": 1, "attributes": {"h": 5}}]
    )["change"]["id"]
    lyr = QgsProject.instance().mapLayersByName(layer)[0]  # an edit outside MCP for QGIS (the user)
    lyr.startEditing()
    lyr.changeAttributeValue(1, lyr.fields().indexFromName("h"), 7)
    lyr.commitChanges()
    conflict = err(registry, "changes.revert", change_id=change)
    assert conflict["code"] == "conflict" and "is now 7" in conflict["message"]
    ok(registry, "changes.revert", change_id=change, force=True)
    assert features(registry, layer)[0]["h"] == 1


def test_failed_call_is_rolled_back(project: Any, registry: Any, host_policy: Any) -> None:
    from mcp_for_qgis_host.toolsets.python import PythonToolset

    host_policy.set_current(host_policy.HostPolicy(python=True))
    registry.register(PythonToolset())
    ok(
        registry,
        "layers.create",
        name="mem",
        geometry="point",
        fields=[{"name": "k", "type": "integer"}],
    )
    ok(registry, "edits.start", layer="mem")
    ok(
        registry,
        "features.add",
        layer="mem",
        features=[{"attributes": {"k": 1}, "geometry": "POINT (1 1)"}],
    )
    code = (
        "lyr = project.mapLayersByName('mem')[0]\n"
        "f = QgsFeature(lyr.fields()); f.setAttributes([2]); lyr.addFeature(f)\n"
        "project.addMapLayer(QgsVectorLayer('Point?crs=EPSG:4326', 'tmp', 'memory'))\n"
        "raise ValueError('boom')"
    )
    error = err(registry, "python.execute", code=code)
    assert error["code"] == "python_error" and "were undone" in error["message"]
    rolled = error["details"]["rolled_back"]
    assert "tmp: layer added" in rolled and any("unsaved edits" in r for r in rolled)
    state = ok(registry, "edits.status", layer="mem")["data"]["sessions"][0]
    assert state["added"] == 1  # the earlier unsaved edit survives; the failed call's is gone
    assert {lyr.name() for lyr in project.mapLayers().values()} == {"mem"}


def test_layer_removal_style_and_settings_revert(
    project: Any, registry: Any, tmp_path: Path
) -> None:
    from qgis.core import QgsProject

    make_sites(registry, tmp_path)
    ok(
        registry,
        "layers.create",
        name="mem",
        geometry="point",
        fields=[{"name": "k", "type": "integer"}],
    )
    ok(
        registry,
        "features.add",
        layer="mem",
        features=[{"attributes": {"k": 4}, "geometry": "POINT (1 1)"}],
    )
    styled = ok(registry, "style.vector", layer="sites", color="#ff0000")["change"]
    assert styled["changes"] == ["sites: style changed"]
    ids = {lyr.name(): lyr.id() for lyr in QgsProject.instance().mapLayers().values()}
    order = [n.name() for n in QgsProject.instance().layerTreeRoot().children()]
    first = ok(registry, "layers.remove", layer="sites")["change"]["id"]
    second = ok(registry, "layers.remove", layer="mem")["change"]["id"]
    ok(registry, "changes.revert", change_id=first)
    restored = ok(registry, "changes.revert", change_id=second)
    assert restored["change"]["changes"] == ["mem: layer added"]  # no spurious "order changed"
    assert {lyr.name(): lyr.id() for lyr in QgsProject.instance().mapLayers().values()} == ids
    assert [n.name() for n in QgsProject.instance().layerTreeRoot().children()] == order
    assert features(registry, "mem")[0]["k"] == 4  # the memory layer's data came back
    sites = QgsProject.instance().mapLayersByName("sites")[0]
    assert sites.renderer().symbol().color().name() == "#ff0000"  # with its style
    ok(registry, "changes.revert", change_id=styled["id"], cascade=True)
    assert sites.renderer().symbol().color().name() != "#ff0000"
    crs = ok(registry, "project.set_crs", crs="EPSG:3857")["change"]["id"]
    ok(registry, "changes.revert", change_id=crs)
    assert QgsProject.instance().crs().authid() != "EPSG:3857"
    extent = {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1, "crs": "EPSG:4326"}
    mark = ok(registry, "bookmarks.add", name="home", extent=extent)["change"]["id"]
    ok(registry, "changes.revert", change_id=mark)
    assert ok(registry, "bookmarks.list")["data"] == []


def test_field_changes_revert_with_values(project: Any, registry: Any, tmp_path: Path) -> None:
    layer = make_sites(registry, tmp_path)
    ok(
        registry,
        "features.add",
        layer=layer,
        features=[{"attributes": {"h": 3, "v": 1.5}, "geometry": "POINT (0 0)"}],
    )
    added = ok(registry, "fields.add", layer=layer, name="w", type="double")["change"]
    assert added["changes"] == ["sites: field(s) added: w"]  # field settings change is quiet
    dropped = ok(registry, "fields.delete", layer=layer, fields=["v"])["change"]["id"]
    ok(registry, "changes.revert", change_id=dropped)
    row = features(registry, layer)[0]
    assert row["v"] == 1.5 and "w" in row  # the dropped field came back with its value
    ok(registry, "changes.revert", change_id=added["id"], cascade=True)
    assert "w" not in features(registry, layer)[0]


def test_files_written_are_logged(project: Any, registry: Any, tmp_path: Path) -> None:
    ok(registry, "layers.create", name="mem", geometry="point")
    out = tmp_path / "out.geojson"
    result = ok(registry, "layers.export", layer="mem", path=str(out))
    assert result["change"]["changes"] == [f"created {out}"]
    entry = last_change(registry)
    assert entry["files"] == [{"path": str(out), "created": True}] and entry["revertable"]
    assert err(registry, "changes.revert", change_id=entry["id"])["code"] == "invalid_arguments"
    gone = ok(registry, "changes.revert", change_id=entry["id"], delete_files=True)
    assert gone["data"]["files_deleted"] == [str(out)] and not out.exists()


def test_project_replacement_is_a_boundary(project: Any, registry: Any) -> None:
    before = ok(registry, "layers.create", name="mem", geometry="point")["change"]["id"]
    new = ok(registry, "project.new", discard_changes=True)
    assert new["change"]["revertable"] is False
    assert "replaced" in err(registry, "changes.revert", change_id=before)["message"]


# --------------------------------------------------------------------------- policy


def test_protected_layers(project: Any, registry: Any, tmp_path: Path, host_policy: Any) -> None:
    from qgis.core import QgsProject

    from mcp_for_qgis_host import safety

    layer = make_sites(registry, tmp_path)
    ok(registry, "features.add", layer=layer, features=[{"geometry": "POINT (0 0)"}])
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("sit*",)))
    safety.protect(list(QgsProject.instance().mapLayers().values()))
    assert (
        err(registry, "features.add", layer=layer, features=[{"geometry": "POINT (1 1)"}])["code"]
        == "protected_layer"
    )
    assert err(registry, "fields.add", layer=layer, name="w", type="double")["code"] in (
        "not_supported",
        "protected_layer",
    )  # read-only: no edit session can start
    removed = err(registry, "layers.remove", layer=layer)
    assert removed["code"] == "protected_layer" and QgsProject.instance().mapLayersByName(layer)
    ok(registry, "style.vector", layer=layer, color="#00ff00")  # display changes are allowed
    over = err(
        registry, "layers.export", layer=layer, path=str(tmp_path / "sites.gpkg"), overwrite=True
    )
    assert over["code"] == "protected_layer"
    assert ok(registry, "edits.status", layer=layer)["data"]["sessions"][0]["read_only"]
    assert len(features(registry, layer)) == 1


def test_write_roots(project: Any, registry: Any, tmp_path: Path, host_policy: Any,
                     monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))  # tmp_path is under /tmp
    host_policy.set_current(host_policy.HostPolicy(write_roots=(str(allowed),)))
    ok(registry, "layers.create", name="mem", geometry="point")
    error = err(registry, "layers.export", layer="mem", path=str(tmp_path / "x.geojson"))
    assert error["code"] == "path_not_allowed" and str(allowed) in error["message"]
    assert err(registry, "project.save", path=str(tmp_path / "p.qgz"))["code"] == "path_not_allowed"
    ok(registry, "layers.export", layer="mem", path=str(allowed / "x.geojson"))
    ok(registry, "layers.export", layer="mem", path=str(tmp_path / "tmp" / "y.geojson"))


def test_malformed_host_policy_fails_closed() -> None:
    from mcp_for_qgis_host.policy import HostPolicy

    broken = HostPolicy.from_env({"MCP_FOR_QGIS_HOST_POLICY": "{not json"})
    assert broken.write_roots == () and not broken.python
    assert HostPolicy.from_env({}) == HostPolicy()


# --------------------------------------------------------------------------- python


#: A library every process can load: itself on POSIX (dlopen(NULL)), kernel32 on Windows.
LIBC = "kernel32" if os.name == "nt" else None


def test_python_execute(project: Any, registry: Any, tmp_path: Path, host_policy: Any,
                        monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    from mcp_for_qgis_host.toolsets.python import PythonToolset

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    host_policy.set_current(host_policy.HostPolicy(python=True, write_roots=(str(allowed),)))
    registry.register(PythonToolset())
    value = ok(registry, "python.execute", code="print('hi')\nx = 6 * 7\nx")["data"]
    assert value["stdout"] == "hi\n" and value["result_json"] == 42
    assert ok(registry, "python.execute", code="x + 1")["data"]["result_json"] == 43  # kept
    assert (
        ok(registry, "python.execute", code="'x' in dir()", reset=True)["data"]["result_json"]
        is False
    )
    assert ok(registry, "python.execute", code="print('a' * 30000)")["data"]["truncated"]
    timeout = err(registry, "python.execute", code="while True:\n    pass", timeout_s=1)
    assert timeout["code"] == "timeout"
    swallow = "try:\n    while True: pass\nexcept Exception:\n    pass"
    assert err(registry, "python.execute", code=swallow, timeout_s=1)["code"] == "timeout"
    assert ok(registry, "python.execute", code="1")["data"]["result_json"] == 1  # still healthy
    denied = err(registry, "python.execute", code=f"open({str(tmp_path / 'x.txt')!r}, 'w')")
    assert "not allowed" in denied["message"]
    ok(registry, "python.execute", code=f"open({str(allowed / 'x.txt')!r}, 'w').write('ok')")
    assert (
        "start processes"
        in err(registry, "python.execute", code="import os; os.system('true')")["message"]
    )
    assert (
        "ctypes"
        in err(registry, "python.execute", code=f"import ctypes; ctypes.CDLL({LIBC!r})")["message"]
    )
    # audit 2026-12-12: threads, the policy itself and UDP got past the guard
    thread = "import threading; threading.Thread(target=print).start()"
    assert "threads" in err(registry, "python.execute", code=thread)["message"]
    swap = ("from mcp_for_qgis_host import policy\n"
            "policy.set_current(policy.HostPolicy(python=True))")  # fmt: skip
    assert "cannot be changed" in err(registry, "python.execute", code=swap)["message"]
    assert host_policy.current().write_roots == (str(allowed),)
    host_policy.set_current(host_policy.HostPolicy(python=True, network=False))
    udp = (
        "import socket\n"
        "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('127.0.0.1', 9))"
    )
    assert "Network" in err(registry, "python.execute", code=udp)["message"]
    host_policy.set_current(host_policy.HostPolicy(python=True, write_roots=(str(allowed),)))
    assert err(registry, "python.execute", code="def (")["code"] == "invalid_arguments"
    add_layer = "project.addMapLayer(QgsVectorLayer('Point', 'py', 'memory')).name()"
    changed = ok(registry, "python.execute", code=add_layer)
    assert changed["data"]["result_json"] == "py" and changed["change"]["changes"] == [
        "py: layer added"
    ]
    entry = last_change(registry)
    assert "addMapLayer" in entry["arguments"]["code"]  # the code is in the log
    ok(registry, "changes.revert", change_id=entry["id"])
    assert not project.mapLayersByName("py")
    host_policy.set_current(host_policy.HostPolicy(python=False))
    assert err(registry, "python.execute", code="1")["code"] == "disabled"


def test_python_toolset_only_when_enabled(qgis_app: Any, host_policy: Any) -> None:
    from mcp_for_qgis_host.headless import build_registry

    host_policy.set_current(host_policy.HostPolicy())
    assert "python.execute" not in build_registry()
    host_policy.set_current(host_policy.HostPolicy(python=True))
    assert "python.execute" in build_registry()


def test_protection_follows_the_layer_and_its_file(
    project: Any, registry: Any, tmp_path: Path, host_policy: Any
) -> None:
    """Audit 2026-12-12: renaming a protected layer, or adding its file again, unprotected it."""
    layer = make_sites(registry, tmp_path)
    ok(registry, "features.add", layer=layer, features=[{"geometry": "POINT (0 0)"}])
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("sites",)))
    ok(registry, "layers.rename", layer="sites", name="anything")  # a display change
    add = {"layer": "anything", "features": [{"geometry": "POINT (1 1)"}]}
    assert err(registry, "features.add", **add)["code"] == "protected_layer"
    assert err(registry, "layers.remove", layer="anything")["code"] == "protected_layer"
    ok(registry, "layers.add", source=str(tmp_path / "sites.gpkg"), name="copy")
    again = {"layer": "copy", "features": [{"geometry": "POINT (2 2)"}]}
    assert err(registry, "features.add", **again)["code"] == "protected_layer"
    assert len(features(registry, "copy")) == 1


def test_protected_path_patterns_see_through_links(
    project: Any, registry: Any, tmp_path: Path, host_policy: Any
) -> None:
    make_sites(registry, tmp_path)
    real = tmp_path / "sites.gpkg"
    link = tmp_path / "link.gpkg"
    symlink_or_skip(link, real)
    ok(registry, "layers.add", source=str(link), name="linked")
    host_policy.set_current(host_policy.HostPolicy(protected_layers=(str(real),)))
    add = {"layer": "linked", "features": [{"geometry": "POINT (1 1)"}]}
    assert err(registry, "features.add", **add)["code"] == "protected_layer"
    # a name with pattern characters matches itself
    ok(registry, "layers.create", name="roads [2024]", geometry="point", crs="EPSG:4326")
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("roads [2024]",)))
    add = {"layer": "roads [2024]", "features": [{"geometry": "POINT (1 1)"}]}
    assert err(registry, "features.add", **add)["code"] == "protected_layer"


# --------------------------------------------------------------------------- reverts keep faith


def test_field_rename_is_logged_and_reverts(
    project: Any, registry: Any, tmp_path: Path, host_policy: Any
) -> None:
    from mcp_for_qgis_host.toolsets.python import PythonToolset

    layer = make_sites(registry, tmp_path)
    ok(registry, "features.add", layer=layer,
       features=[{"attributes": {"h": 3, "v": 1.5}, "geometry": "POINT (0 0)"}])  # fmt: skip
    renamed = ok(registry, "fields.rename", layer=layer, field="h", new_name="height")["change"]
    assert renamed["changes"] == ["sites: field(s) renamed: h to height"] and renamed["revertable"]
    assert features(registry, layer)[0]["height"] == 3
    ok(registry, "changes.revert", change_id=renamed["id"])
    row = features(registry, layer)[0]
    assert row["h"] == 3 and "height" not in row  # the old name is back, with its values
    # A rename and a new value in one save: both are undone.
    host_policy.set_current(host_policy.HostPolicy(python=True))
    registry.register(PythonToolset())
    code = (
        "lyr = project.mapLayersByName('sites')[0]\n"
        "lyr.startEditing()\n"
        "lyr.renameAttribute(lyr.fields().indexFromName('v'), 'value')\n"
        "lyr.changeAttributeValue(1, lyr.fields().indexFromName('value'), 9.5)\n"
        "lyr.commitChanges()"
    )
    both = ok(registry, "python.execute", code=code)["change"]
    assert features(registry, layer)[0]["value"] == 9.5
    # Renamed again by hand since: the revert says so instead of reporting success.
    lyr = project.mapLayersByName(layer)[0]
    lyr.startEditing()
    lyr.renameAttribute(lyr.fields().indexFromName("value"), "val")
    lyr.commitChanges()
    conflict = err(registry, "changes.revert", change_id=both["id"])
    assert conflict["code"] == "conflict" and "value" in conflict["message"]
    lyr.startEditing()
    lyr.renameAttribute(lyr.fields().indexFromName("val"), "value")
    lyr.commitChanges()
    ok(registry, "changes.revert", change_id=both["id"])
    assert features(registry, layer)[0]["v"] == 1.5
    # A failed call is rolled back through the same path.
    failing = code.replace("'v'", "'h'").replace("'value'", "'hh'") + "\nraise ValueError('boom')"
    error = err(registry, "python.execute", code=failing)
    assert any("field(s) renamed: h to hh" in line for line in error["details"]["rolled_back"])
    assert features(registry, layer)[0]["h"] == 3


def test_restored_memory_layer_keeps_older_reverts_right(project: Any, registry: Any) -> None:
    ok(registry, "layers.create", name="mem", geometry="point", crs="EPSG:3857",
       fields=[{"name": "k", "type": "integer"}])  # fmt: skip
    ok(registry, "features.add", layer="mem", features=[
        {"attributes": {"k": i}, "geometry": f"POINT ({i} 0)"} for i in range(1, 6)
    ])  # fmt: skip
    upd = ok(
        registry, "features.update", layer="mem", updates=[{"fid": 4, "attributes": {"k": 40}}]
    )["change"]["id"]
    ok(registry, "features.delete", layer="mem", fids=[3])
    removed = ok(registry, "layers.remove", layer="mem")["change"]["id"]
    ok(registry, "changes.revert", change_id=removed)
    # The memory layer came back with new feature ids (1, 2, 4, 5 are now 1 to 4).
    assert {r["k"]: r["_fid"] for r in features(registry, "mem")} == {1: 1, 2: 2, 40: 3, 5: 4}
    ok(registry, "changes.revert", change_id=upd, cascade=True)
    assert sorted(r["k"] for r in features(registry, "mem")) == [1, 2, 3, 4, 5]


def test_fid_map_translates_by_time_or_says_it_cannot() -> None:
    from mcp_for_qgis_host.journal import FidMap

    fids = FidMap()
    before = fids.epoch("a")
    # A restored layer: 1, 2, 4, 5 are now 1 to 4. Ids are reused, so 5 is 4 and not 4 -> 3.
    fids.record("a", {1: 1, 2: 2, 4: 3, 5: 4}, total=True)
    assert [fids("a", f, before) for f in (1, 4, 5)] == [1, 3, 4]
    assert fids("a", 4, fids.epoch("a")) == 4  # named after the renumbering: unchanged
    assert fids("a", 3, before) == FidMap.NO_FEATURE  # deleted before it; today's 3 is another
    fids.record("a", {fids.track("a", 3, before): 9})  # a revert added the old 3 back
    assert fids("a", 3, before) == 9 and fids("a", 4, before) == 3 and fids.known("a", before)
    fids.lose("a")
    assert not fids.known("a", before) and fids.known("a", fids.epoch("a"))


def test_revert_keeps_what_the_user_changed_since(
    project: Any, registry: Any, tmp_path: Path
) -> None:
    from qgis.core import (
        QgsBookmark,
        QgsCoordinateReferenceSystem,
        QgsRectangle,
        QgsReferencedRectangle,
    )
    from qgis.PyQt.QtGui import QColor

    extent = {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1, "crs": "EPSG:4326"}
    home = ok(registry, "bookmarks.add", name="home", extent=extent)["change"]["id"]
    work = ok(registry, "bookmarks.add", name="work", extent=extent)["change"]["id"]
    mine = QgsBookmark()  # added by hand, after the tool calls
    mine.setName("mine")
    mine.setExtent(
        QgsReferencedRectangle(QgsRectangle(0, 0, 2, 2), QgsCoordinateReferenceSystem("EPSG:4326"))
    )
    manager = project.bookmarkManager()
    manager.addBookmark(mine)
    ok(registry, "changes.revert", change_id=home)  # another bookmark's entry is no conflict
    assert [b["name"] for b in ok(registry, "bookmarks.list")["data"]] == ["work", "mine"]
    moved = next(b for b in manager.bookmarks() if b.name() == "work")
    moved.setGroup("edited by hand")
    manager.updateBookmark(moved)
    conflict = err(registry, "changes.revert", change_id=work)
    assert conflict["code"] == "conflict" and "work" in conflict["message"]
    assert len(manager.bookmarks()) == 2  # nothing was touched
    ok(registry, "changes.revert", change_id=work, force=True)
    assert [b["name"] for b in ok(registry, "bookmarks.list")["data"]] == ["mine"]

    make_sites(registry, tmp_path)
    styled = ok(registry, "style.vector", layer="sites", color="#ff0000")["change"]["id"]
    sites = project.mapLayersByName("sites")[0]
    sites.renderer().symbol().setColor(QColor("#00ff00"))  # restyled by hand since
    conflict = err(registry, "changes.revert", change_id=styled)
    assert conflict["code"] == "conflict" and "style of sites" in conflict["message"]
    assert sites.renderer().symbol().color().name() == "#00ff00"
    sites.renderer().symbol().setColor(QColor("#ff0000"))  # as the call left it
    named = ok(registry, "layers.rename", layer="sites", name="places")["change"]["id"]
    node = project.layerTreeRoot().findLayer(sites.id())
    node.setItemVisibilityChecked(False)  # by hand: a setting the call did not change
    ok(registry, "changes.revert", change_id=named)
    assert sites.name() == "sites" and not node.itemVisibilityChecked()
    ok(registry, "changes.revert", change_id=styled)
    assert sites.renderer().symbol().color().name() not in ("#ff0000", "#00ff00")


def test_removed_join_target_reverts(project: Any, registry: Any) -> None:
    for name in ("towns", "census"):
        fields = [{"name": "code", "type": "integer"}, {"name": name[:3], "type": "integer"}]
        ok(registry, "layers.create", name=name, geometry="point", crs="EPSG:3857", fields=fields)
        row = {"attributes": {"code": 1, name[:3]: 7}, "geometry": "POINT (0 0)"}
        ok(registry, "features.add", layer=name, features=[row])
    ok(registry, "fields.join", layer="towns", join_layer="census", field="code",
       join_field="code")  # fmt: skip
    assert features(registry, "towns")[0]["census_cen"] == 7
    removed = ok(registry, "layers.remove", layer="census")["change"]
    assert removed["revertable"]
    ok(registry, "changes.revert", change_id=removed["id"])
    assert features(registry, "towns")[0]["census_cen"] == 7  # the join works again


def test_files_only_revert_is_marked(project: Any, registry: Any, tmp_path: Path) -> None:
    ok(registry, "layers.create", name="mem", geometry="point")
    out = tmp_path / "out.geojson"
    entry = ok(registry, "layers.export", layer="mem", path=str(out))["change"]["id"]
    gone = ok(registry, "changes.revert", change_id=entry, delete_files=True)
    assert gone["data"]["files_deleted"] == [str(out)] and not out.exists()
    log = {e["id"]: e for e in ok(registry, "changes.list", limit=50)["data"]["changes"]}
    assert log[entry]["status"] == "reverted" and not log[entry]["revertable"]
    revert = log[log[entry]["reverted_by"]]
    assert revert["changes"] == [f"deleted {out}"] and revert["reverts"] == [entry]
    assert not revert["revertable"] and "cannot be restored" in revert["problems"][0]
    assert err(registry, "changes.revert", change_id=entry)["code"] == "already_reverted"


def test_job_output_file_is_noted(
    project: Any, registry: Any, tmp_path: Path, data_dir: Path
) -> None:
    import shutil

    folder = tmp_path / "processing_mcp_for_qgis_0123456789abcdef0123456789abcdef" / "j0123456789"
    folder.mkdir(parents=True)
    out = folder / "OUTPUT.geojson"
    shutil.copy(data_dir / "points.geojson", out)
    added = ok(registry, "layers.add", source=str(out))["change"]  # as a finished job does
    assert f"created {out}" in added["changes"] and added["revertable"]
    assert last_change(registry)["files"] == [{"path": str(out), "created": True}]
    plain = ok(registry, "layers.add", source=str(data_dir / "points.geojson"), name="own")
    assert plain["change"]["changes"] == ["own: layer added"]  # the user's file: not ours
    ok(registry, "changes.revert", change_id=added["id"], delete_files=True)
    assert not out.exists() and [lyr.name() for lyr in project.mapLayers().values()] == ["own"]


def test_update_can_remove_a_geometry(project: Any, registry: Any, tmp_path: Path) -> None:
    """Audit: a geometry could be replaced but never removed."""
    layer = make_sites(registry, tmp_path)
    ok(registry, "features.add", layer=layer, features=[
        {"attributes": {"name": n, "h": i}, "geometry": f"POINT ({i} {i})"}
        for i, n in enumerate("ab")
    ])  # fmt: skip
    both = [{"fid": 1, "geometry": "POINT (5 5)", "remove_geometry": True}]
    assert err(registry, "features.update", layer=layer, updates=both)["code"] == \
        "invalid_arguments"  # fmt: skip
    done = ok(registry, "features.update", layer=layer,
              updates=[{"fid": 1, "remove_geometry": True}])  # fmt: skip
    assert done["data"]["changes"] == [{"fid": 1, "geometry": None}]
    assert "geometry_changed" not in codes(done)
    stored = {f.id(): f.geometry() for f in project.mapLayersByName(layer)[0].getFeatures()}
    assert stored[1].isNull()
    assert stored[2].asWkt() == "Point (1 1)"
    # read from the file again, not from the layer's cache
    from qgis.core import QgsVectorLayer

    fresh = QgsVectorLayer(project.mapLayersByName(layer)[0].source(), "fresh", "ogr")
    assert {f.id(): f.hasGeometry() for f in fresh.getFeatures()} == {1: False, 2: True}
    # the change is in the log and can be undone
    ok(registry, "changes.revert", change_id=last_change(registry)["id"])
    again = {f.id(): f.geometry().asWkt() for f in fresh.getFeatures()}
    assert again == {1: "Point (0 0)", 2: "Point (1 1)"}
    # a table without geometry has none to remove
    ok(registry, "layers.create", name="notes", geometry="none",
       path=str(tmp_path / "notes.gpkg"), fields=[{"name": "t", "type": "string"}])  # fmt: skip
    ok(registry, "features.add", layer="notes", features=[{"attributes": {"t": "x"}}])
    bad = err(registry, "features.update", layer="notes",
              updates=[{"fid": 1, "remove_geometry": True}])  # fmt: skip
    assert bad["code"] == "invalid_arguments"


def test_python_execute_guards_qt_classes(project: Any, registry: Any, tmp_path: Path,
                                          host_policy: Any,
                                          monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    """Audit: QFile, QDir and QProcess got past the guard (they work in C++)."""
    from qgis.PyQt.QtCore import QFile

    from mcp_for_qgis_host.toolsets.python import PythonToolset

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    host_policy.set_current(host_policy.HostPolicy(python=True, write_roots=(str(allowed),)))
    registry.register(PythonToolset())
    head = "from qgis.PyQt.QtCore import QFile, QDir, QProcess, QIODevice, QSaveFile\n"
    head += "from qgis.PyQt.QtGui import QImage\n"
    refused = {
        "remove": f"QFile({str(outside)!r}).remove()",
        "static remove": f"QFile.remove({str(outside)!r})",
        "rename": f"QFile({str(outside)!r}).rename({str(allowed / 'moved.txt')!r})",
        "copy out": f"QFile.copy({str(outside)!r}, {str(tmp_path / 'copy.txt')!r})",
        "open": f"f = QFile({str(outside)!r}); f.open(QIODevice.OpenModeFlag.WriteOnly)",
        "save file": f"f = QSaveFile({str(tmp_path / 's.txt')!r}); "
                     "f.open(QIODevice.OpenModeFlag.WriteOnly)",
        "mkdir": f"QDir({str(tmp_path)!r}).mkdir('made')",
        "rmtree": f"QDir({str(tmp_path)!r}).removeRecursively()",
        "image": f"QImage(2, 2, QImage.Format.Format_RGB32).save({str(tmp_path / 'i.png')!r})",
    }  # fmt: skip
    for what, code in refused.items():
        message = err(registry, "python.execute", code=head + code)["message"]
        assert "not allowed" in message, (what, message)
    assert outside.read_text() == "keep"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["allowed", "keep.txt", "tmp"]
    for code in ("QProcess.startDetached('true')", "QProcess().start('true')",
                 "QProcess.execute('true')"):  # fmt: skip
        assert "start processes" in err(registry, "python.execute", code=head + code)["message"]
    # reading, and writing where the policy allows it, still work
    read = (
        f"f = QFile({str(outside)!r}); f.open(QIODevice.OpenModeFlag.ReadOnly); bytes(f.readAll())"
    )
    assert ok(registry, "python.execute", code=head + read)["data"]["result"] == "b'keep'"
    write = (f"f = QFile({str(allowed / 'w.txt')!r}); f.open(QIODevice.OpenModeFlag.WriteOnly); "
             "f.write(b'ok'); f.close()")  # fmt: skip
    ok(registry, "python.execute", code=head + write)
    assert (allowed / "w.txt").read_text() == "ok"
    host_policy.set_current(host_policy.HostPolicy(python=True, network=False))
    net = ("from qgis.PyQt.QtNetwork import QNetworkAccessManager, QNetworkRequest\n"
           "from qgis.PyQt.QtCore import QUrl\n"
           "QNetworkAccessManager().get(QNetworkRequest(QUrl('http://127.0.0.1:9/')))")  # fmt: skip
    assert "Network" in err(registry, "python.execute", code=net)["message"]
    blocking = ("from qgis.PyQt.QtNetwork import QNetworkRequest\n"
                "from qgis.PyQt.QtCore import QUrl\n"
                "request = QNetworkRequest(QUrl('http://127.0.0.1:9/'))\n"
                "QgsBlockingNetworkRequest().get(request)")  # fmt: skip
    assert "Network" in err(registry, "python.execute", code=blocking)["message"]
    # outside a run the classes are untouched
    assert QFile.remove(str(outside)) and not outside.exists()
    assert type(vars(QFile)["remove"]).__name__ != "function"
