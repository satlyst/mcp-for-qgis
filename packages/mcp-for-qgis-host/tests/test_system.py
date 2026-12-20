# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""system.diagnose: each check must fire when its problem is present."""

from __future__ import annotations

import builtins
import os
import sys
from typing import Any

import pytest

from mcp_for_qgis_host.toolsets import system

pytestmark = pytest.mark.qgis


def checks(result: dict[str, Any]) -> dict[str, str]:
    return {c["name"]: c["status"] for c in result["data"]["checks"]}


def test_healthy_install(registry: Any) -> None:
    res = registry.call("system.diagnose", {})
    assert res["is_error"] is False
    data = res["data"]
    assert data["ok"] is True and data["providers"]["native"] > 100
    assert {"qgis", "gdal", "proj", "qt", "python", "numpy"} <= set(data["versions"])
    got = checks(res)
    assert got["PROJ"] == "ok" and got["Processing"] == "ok" and got["remote reads"] == "skip"


def test_low_disk_and_missing_driver(registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system, "MIN_FREE_BYTES", 1 << 62)
    monkeypatch.setitem(system.KEY_DRIVERS, "NoSuchDriver", "nothing")
    res = registry.call("system.diagnose", {})
    got = checks(res)
    assert got["temp folder"] == "warn" and got["GDAL drivers"] == "warn"
    assert res["data"]["ok"] is True  # warnings, not failures
    assert {w["code"] for w in res["warnings"]} == {"environment_problem"}
    assert res["data"]["checks"][0]["status"] == "warn"  # problems first


def test_broken_numpy_is_a_failure(registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def broken(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "osgeo" and args and args[2] and "gdal_array" in args[2]:
            raise ImportError("numpy.core.multiarray failed to import")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "osgeo.gdal_array", raising=False)
    monkeypatch.setattr(builtins, "__import__", broken)
    res = registry.call("system.diagnose", {})
    monkeypatch.setattr(builtins, "__import__", real_import)
    assert checks(res)["NumPy"] == "fail" and res["data"]["ok"] is False
    assert any(w["severity"] == "critical" for w in res["warnings"])


def test_grass_without_binaries(registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class NoGrass:
        @staticmethod
        def installedVersion() -> None:
            return None

    monkeypatch.setattr(system, "_grass_check", lambda: system.Check("GRASS", "skip", ""))
    assert checks(registry.call("system.diagnose", {}))["GRASS"] == "skip"
    monkeypatch.undo()

    import importlib

    for module in ("grassprovider.grass_utils", "grassprovider.Grass7Utils"):
        try:
            mod = importlib.import_module(module)
        except ImportError:
            continue
        name = "GrassUtils" if module.endswith("grass_utils") else "Grass7Utils"
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, NoGrass)
    assert system._grass_check().status == "fail"


def test_grass_gets_a_second_chance(registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real CI run (fresh Windows): QGIS's first "grass -v" in a process found nothing and the
    next ones worked, so QGIS 3 loaded no GRASS algorithm for the session."""
    from qgis.core import QgsApplication

    from mcp_for_qgis_host import runtime

    runtime.ensure_processing()
    provider = QgsApplication.processingRegistry().providerById("grass")
    if provider is None:
        pytest.skip("no GRASS provider in this QGIS")
    calls: list[bool] = []

    class Flaky:
        version: str | None = None

        @staticmethod
        def installedVersion(run: bool = False) -> str | None:
            calls.append(run)
            if len(calls) == 1:
                return None
            Flaky.version = "8.5.0"
            return Flaky.version

    reloaded: list[bool] = []
    monkeypatch.setattr(runtime, "grass_utils", lambda: Flaky)
    monkeypatch.setattr(provider, "algorithms", lambda: [])  # as QGIS 3 left it
    monkeypatch.setattr(provider, "refreshAlgorithms", lambda: reloaded.append(True))
    assert runtime.ready_grass() is True
    assert calls == [True, True] and reloaded == [True]  # asked again, then reloaded
    calls.clear()
    assert runtime.ready_grass() is True and calls == []  # known: GRASS is not run again

    class Never:
        version: str | None = None

        @staticmethod
        def installedVersion(run: bool = False) -> None:
            calls.append(run)

    monkeypatch.setattr(runtime, "grass_utils", lambda: Never)
    assert runtime.ready_grass() is False and calls == [True] * runtime.GRASS_RETRIES


def test_remote_read_failure(registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system, "REMOTE_TEST", "/vsicurl/http://127.0.0.1:9/missing.tif")
    res = registry.call("system.diagnose", {"network": True})
    assert checks(res)["remote reads"] == "fail"


def test_unwritable_tmpdir(registry: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real run: TMPDIR unwritable was reported fine (Python fell back to /tmp; QGIS does not)."""

    def set_temp(folder: Any) -> None:
        for name in ("TMPDIR", "TMP", "TEMP"):  # Qt reads TMP, then TEMP, on Windows
            monkeypatch.setenv(name, str(folder))

    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(0o555)
    set_temp(locked)
    try:
        # root (CI containers) can write anyway; so can anyone on Windows (no POSIX modes)
        if os.name == "posix" and not os.access(locked, os.W_OK):
            assert checks(registry.call("system.diagnose", {}))["temp folder"] == "fail"
        set_temp(tmp_path / "missing")
        assert checks(registry.call("system.diagnose", {}))["temp folder"] == "fail"
    finally:
        locked.chmod(0o755)
