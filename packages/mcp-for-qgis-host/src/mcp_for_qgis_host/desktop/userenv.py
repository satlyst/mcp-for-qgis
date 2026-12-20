# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
r"""The user's own environment, for programs QGIS Desktop starts that are not part of QGIS.

On Windows QGIS is started by a script that replaces ``PATH`` with QGIS's own folders and sets
``PYTHONHOME`` and ``PYTHONPATH`` to QGIS's Python. A program started from QGIS inherits that: the
``mcp-for-qgis`` command is not found although the user has it on their ``PATH``, and if given by
its full path it starts with QGIS's Python settings and fails (or cannot find ``claude``).

:func:`environment` gives such a program what a new terminal would give it: the ``PATH`` from the
user's and the machine's settings, and no Python variables. On Linux and macOS QGIS keeps the
user's environment, so only the Python variables are dropped.
"""

from __future__ import annotations

import os
import shutil
import sys

#: Set by QGIS's launcher for QGIS's own Python; wrong for any other Python.
PYTHON_VARIABLES = ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "PYTHONUTF8")


def user_path() -> str:
    """The ``PATH`` a new terminal of this user would have."""
    current = os.environ.get("PATH", "")
    parts: list[str] = []
    for value in (*_registry_paths(), os.environ.get("MCP_FOR_QGIS_USER_PATH", ""), current):
        for folder in value.split(os.pathsep):
            if folder and folder not in parts:
                parts.append(folder)
    return os.pathsep.join(parts)


def _registry_paths() -> list[str]:
    """``Path`` of the machine, then of the user, as Windows stores them (none elsewhere)."""
    found: list[str] = []
    if sys.platform == "win32":
        import winreg

        machine = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        for root, key in (
            (winreg.HKEY_LOCAL_MACHINE, machine),
            (winreg.HKEY_CURRENT_USER, "Environment"),
        ):
            try:
                with winreg.OpenKey(root, key) as handle:
                    value, _kind = winreg.QueryValueEx(handle, "Path")
            except OSError:
                continue
            if isinstance(value, str) and value:
                found.append(winreg.ExpandEnvironmentStrings(value))
    return found


def environment() -> dict[str, str]:
    """The environment for a program of the user's (not QGIS's own)."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in PYTHON_VARIABLES}
    for key in [k for k in env if k.upper() == "PATH"]:
        del env[key]
    env["PATH"] = user_path()
    return env


def which(command: str) -> str | None:
    """Find ``command`` on the user's ``PATH`` (QGIS's own on Windows lacks the user's folders)."""
    return shutil.which(command, path=user_path())
