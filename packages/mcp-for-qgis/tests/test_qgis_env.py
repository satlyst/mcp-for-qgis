# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The Windows QGIS environment: found from a fake install tree on any platform, and from the
real launcher where QGIS for Windows is installed."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_for_qgis import discovery, qgis_env


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the Windows code paths (the file system stays the real one)."""
    monkeypatch.setattr(qgis_env.sys, "platform", "win32")
    qgis_env._captured.cache_clear()


def install(root: Path, launcher: str = "python-qgis.bat", grass: str | None = None) -> Path:
    """A folder that looks like a QGIS install to ``qgis_env``."""
    (root / "bin").mkdir(parents=True)
    (root / "bin" / launcher).write_text("@python %*\n")
    python = root / "apps" / "Python312"
    python.mkdir(parents=True)
    (python / "python.exe").write_text("")
    if grass:
        (root / "apps" / "grass" / grass / "etc").mkdir(parents=True)
        (root / "apps" / "grass" / grass / "etc" / "env.bat").write_text("")
    return root


def venv_on(root: Path, folder: Path) -> Path:
    scripts = folder / "Scripts"
    scripts.mkdir(parents=True)
    (folder / "pyvenv.cfg").write_text(
        f"home = {root / 'apps' / 'Python312'}\ninclude-system-site-packages = true\n"
    )
    (scripts / "python.exe").write_text("")
    return scripts / "python.exe"


def test_nothing_to_do_off_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(qgis_env.sys, "platform", "linux")
    root = install(tmp_path / "QGIS 4.4.0")
    assert qgis_env.install_roots() == []
    assert qgis_env.environment_for(str(root / "apps" / "Python312" / "python.exe")) == {}
    assert qgis_env.interpreter(str(root / "bin" / "python-qgis.bat")).endswith(".bat")


def test_install_roots_prefer_the_named_one_then_the_newest(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = install(tmp_path / "QGIS 3.44.16", "python-qgis-ltr.bat")
    new = install(tmp_path / "QGIS 4.4.0")
    older = install(tmp_path / "QGIS 3.40.9", "python-qgis-ltr.bat")
    (tmp_path / "QGIS 9.9.9").mkdir()  # no launcher: not an install
    named = install(tmp_path / "custom")
    monkeypatch.setattr(qgis_env, "INSTALL_GLOBS", (str(tmp_path / "QGIS *"),))
    monkeypatch.delenv("OSGEO4W_ROOT", raising=False)
    monkeypatch.delenv("MCP_FOR_QGIS_QGIS_ROOT", raising=False)
    assert qgis_env.install_roots() == [new, old, older]  # 3.44.16 is newer than 3.40.9
    monkeypatch.setenv("MCP_FOR_QGIS_QGIS_ROOT", str(named))
    assert qgis_env.install_roots() == [named, new, old, older]
    assert qgis_env.launcher(old) == old / "bin" / "python-qgis-ltr.bat"
    assert qgis_env.launcher(tmp_path / "QGIS 9.9.9") is None


def test_root_for_interpreters_launchers_and_venvs(windows: None, tmp_path: Path) -> None:
    root = install(tmp_path / "QGIS 4.4.0")
    python = root / "apps" / "Python312" / "python.exe"
    assert qgis_env.root_for(str(python)) == (root, False)
    assert qgis_env.root_for(str(root / "bin" / "python3.exe")) == (root, False)
    assert qgis_env.root_for(str(root / "bin" / "python-qgis.bat")) == (root, False)
    venv = venv_on(root, tmp_path / "work" / ".venv")
    assert qgis_env.root_for(str(venv)) == (root, True)
    other = tmp_path / "elsewhere" / "python.exe"
    assert qgis_env.root_for(str(other)) == (None, False)


def launcher_env(root: Path) -> dict[str, str]:
    """What QGIS's launcher would build (the parts that matter here)."""
    return {
        **{k: v for k, v in os.environ.items() if k.upper() in qgis_env._BASELINE},
        "PATH": f"{root}\\apps\\qgis\\bin;{root}\\bin;C:\\WINDOWS\\system32",
        "PYTHONHOME": f"{root}\\apps\\Python312",
        "PYTHONEXECUTABLE": f"{root}\\bin\\python3.exe",
        "PYTHONPATH": f"{root}\\apps\\qgis\\python;",
        "QGIS_PREFIX_PATH": f"{root}/apps/qgis",
        "OSGEO4W_ROOT": str(root),
    }


def test_environment_is_what_the_launcher_changed(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = install(tmp_path / "QGIS 4.4.0")
    python = str(root / "apps" / "Python312" / "python.exe")
    calls: list[Any] = []

    def dump(command: Any, env: dict[str, str]) -> tuple[str, dict[str, str]]:
        calls.append(command)
        assert "PYTHONPATH" not in env and "UNTOUCHED" not in env  # the caller's stay out
        return python, launcher_env(root)

    monkeypatch.setenv("PYTHONPATH", "from-the-callers-venv")
    monkeypatch.setenv("UNTOUCHED", "by the launcher")
    monkeypatch.setattr(qgis_env, "_dump", dump)
    env = qgis_env.environment_for(python)
    assert env["PYTHONHOME"].endswith("Python312") and env["OSGEO4W_ROOT"] == str(root)
    assert env["PATH"].startswith(f"{root}\\apps\\qgis\\bin")
    assert "UNTOUCHED" not in env and "SYSTEMROOT" not in {k.upper() for k in env}

    # a virtualenv on that Python: the variables that would hide the virtualenv are left out
    venv = venv_on(root, tmp_path / ".venv")
    for_venv = qgis_env.environment_for(str(venv))
    assert "PYTHONHOME" not in for_venv and "PYTHONEXECUTABLE" not in for_venv
    assert for_venv["PYTHONPATH"] == env["PYTHONPATH"] and for_venv["PATH"] == env["PATH"]

    # the launcher is run once per install, and stands for its interpreter
    assert qgis_env.interpreter(str(root / "bin" / "python-qgis.bat")) == python
    assert len(calls) == 1
    assert qgis_env.interpreter(python) == python
    assert qgis_env.environment_for(str(tmp_path / "other" / "python.exe")) == {}


def test_grass_is_added_as_qgis_desktop_does(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = install(tmp_path / "QGIS 3.44.16", "python-qgis-ltr.bat", grass="grass85")
    (root / "apps" / "grass" / "grass84" / "etc").mkdir(parents=True)
    (root / "apps" / "grass" / "grass84" / "etc" / "env.bat").write_text("")
    python = str(root / "apps" / "Python312" / "python.exe")
    gisbase = str(root / "apps" / "grass" / "grass85")

    def dump(command: Any, env: dict[str, str]) -> tuple[str, dict[str, str]]:
        if isinstance(command, list):  # QGIS's Python launcher
            return python, launcher_env(root)
        assert "grass85" in command and "grass84" not in command  # the newest GRASS
        assert env["QGIS_PREFIX_PATH"]  # run in the launcher's environment
        return python, {**env, "GISBASE": gisbase, "PATH": env["PATH"] + ";C:\\RStudio"}

    monkeypatch.setattr(qgis_env, "_dump", dump)
    env = qgis_env.environment_for(python)
    parts = env["PATH"].split(os.pathsep)
    assert env["GISBASE"] == gisbase
    assert parts[:2] == [os.path.join(gisbase, "lib"), os.path.join(gisbase, "bin")]
    assert "C:\\RStudio" not in env["PATH"]  # GRASS's extras stay out, as in qgis.bat


def test_a_launcher_that_fails_is_reported_not_fatal(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = install(tmp_path / "QGIS 4.4.0", grass="grass85")
    python = str(root / "apps" / "Python312" / "python.exe")

    def run(command: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="'python' is not found\n")

    monkeypatch.setattr(qgis_env.subprocess, "run", run)
    assert qgis_env.environment_for(python) == {}
    bat = str(root / "bin" / "python-qgis.bat")
    assert qgis_env.interpreter(bat) == bat

    # GRASS's script failing leaves the QGIS environment as it was
    qgis_env._captured.cache_clear()
    outputs = iter(
        [f'{qgis_env._MARK}["{python.replace(os.sep, "/")}", {{"PATH": "p", "A": "1"}}]\n', ""]
    )

    def run_once(command: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(qgis_env.subprocess, "run", run_once)
    env = qgis_env.environment_for(python)
    assert env["A"] == "1" and "GISBASE" not in env


def test_candidates_use_the_interpreter_behind_each_launcher(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = install(tmp_path / "QGIS 4.4.0")
    python = str(root / "apps" / "Python312" / "python.exe")
    monkeypatch.setattr(qgis_env, "INSTALL_GLOBS", (str(tmp_path / "QGIS *"),))
    monkeypatch.delenv("OSGEO4W_ROOT", raising=False)
    monkeypatch.delenv("MCP_FOR_QGIS_QGIS_ROOT", raising=False)
    monkeypatch.delenv("MCP_FOR_QGIS_QGIS_PYTHON", raising=False)
    monkeypatch.setattr(qgis_env, "_dump", lambda command, env: (python, launcher_env(root)))
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    assert discovery.candidates() == [sys.executable, python]


@pytest.mark.qgis
@pytest.mark.skipif(sys.platform != "win32", reason="QGIS for Windows")
def test_real_launcher_environment() -> None:
    """With QGIS for Windows installed: its Python imports qgis with this environment only."""
    roots = qgis_env.install_roots()
    if not roots:
        pytest.skip("no QGIS install in the usual places")
    qgis_env._captured.cache_clear()
    bat = qgis_env.launcher(roots[0])
    assert bat is not None
    python = qgis_env.interpreter(str(bat))
    assert Path(python).is_file() and Path(python).name.lower() == "python.exe"
    assert "~" not in python  # the long path, not OSGeo4W's 8.3 form
    env = qgis_env.environment_for(python)
    assert env["QGIS_PREFIX_PATH"] and env["PYTHONHOME"]
    base = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    code = "from qgis.core import Qgis; import ssl, sqlite3; print(Qgis.version())"
    done = subprocess.run(
        [python, "-c", code], env={**base, **env}, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0 and done.stdout.strip()[0].isdigit(), done.stderr
