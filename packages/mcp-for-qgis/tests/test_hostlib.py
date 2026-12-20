# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The bundled host: found in a wheel install, absent in a checkout, first on PYTHONPATH."""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from mcp_for_qgis import hostlib

REPO = Path(__file__).resolve().parents[3]


def test_checkout_has_no_bundle() -> None:
    assert hostlib.bundled() is None
    env = {"PYTHONPATH": "/x"}
    assert hostlib.with_host_path(env) is env


def test_bundle_goes_first_and_only_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(hostlib, "bundled", lambda: tmp_path)
    env = {"PYTHONPATH": os.pathsep.join(["/a", str(tmp_path), "/b"]), "KEEP": "1"}
    out = hostlib.with_host_path(env)
    assert out["PYTHONPATH"].split(os.pathsep) == [str(tmp_path), "/a", "/b"]
    assert out["KEEP"] == "1"
    assert env["PYTHONPATH"].startswith("/a")  # the input is not changed
    assert hostlib.with_host_path({})["PYTHONPATH"] == str(tmp_path)


def test_bundled_needs_the_host_package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = tmp_path / "mcp_for_qgis" / "hostlib.py"
    module.parent.mkdir()
    module.write_text("")
    monkeypatch.setattr(hostlib, "__file__", str(module))
    assert hostlib.bundled() is None
    host = module.parent / "_hostlib" / "mcp_for_qgis_host"
    host.mkdir(parents=True)
    (host / "__init__.py").write_text("")
    assert hostlib.bundled() == module.parent / "_hostlib"


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")
def test_wheel_carries_host_and_protocol(tmp_path: Path) -> None:
    subprocess.run(
        ["uv", "build", "--wheel", "--package", "mcp-for-qgis", "-o", str(tmp_path)],
        cwd=REPO, check=True, capture_output=True, timeout=110,
    )  # fmt: skip
    (wheel,) = tmp_path.glob("mcp_for_qgis-*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    assert "mcp_for_qgis/_hostlib/mcp_for_qgis_host/headless.py" in names
    assert "mcp_for_qgis/_hostlib/mcp_for_qgis_protocol/__init__.py" in names
    top = {n.split("/")[2] for n in names if n.startswith("mcp_for_qgis/_hostlib/")}
    assert top == {"mcp_for_qgis_host", "mcp_for_qgis_protocol"}  # nothing else on that path
