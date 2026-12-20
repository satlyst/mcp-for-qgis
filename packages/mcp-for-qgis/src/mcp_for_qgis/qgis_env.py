# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
r"""The process environment a QGIS Python needs, on platforms where it is not the default.

On Linux and macOS the QGIS Python imports ``qgis.core`` as it is. On Windows (the standalone
MSI in ``C:\Program Files\QGIS x.y.z`` or the OSGeo4W network installer in ``C:\OSGeo4W``) it
does not: ``bin\python-qgis-ltr.bat`` (or ``python-qgis.bat``) first runs ``o4w_env.bat`` and
the ``etc\ini\*.bat`` scripts. They replace ``PATH`` with the QGIS, Qt and GDAL DLL folders and
set ``PYTHONHOME``, ``PYTHONPATH``, ``QGIS_PREFIX_PATH``, ``QT_PLUGIN_PATH``, ``GDAL_DATA``,
``PROJ_DATA`` and more. That logic differs between QGIS releases (Qt5 and Qt6, LTR and latest),
so it is not copied here: QGIS's own launcher is run once and the variables it changed are read
back.

The result applies to the QGIS interpreter itself and to a virtualenv created on it (the
development setup). For a virtualenv ``PYTHONHOME`` and ``PYTHONEXECUTABLE`` are left out: with
them Python ignores the virtualenv and its ``site-packages``.

``PATH`` is the launcher's clean one on purpose (QGIS Desktop runs the same way): DLLs of
another GDAL, Qt or SQLite on the user's ``PATH`` (Anaconda, PostgreSQL) would otherwise be
loaded into QGIS.

The server never imports QGIS: this module only starts QGIS's launcher script.
"""

from __future__ import annotations

import functools
import glob
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

#: Launcher scripts in an install's ``bin`` folder, preferred first.
LAUNCHERS = ("python-qgis-ltr.bat", "python-qgis.bat")

#: Where QGIS is usually installed on Windows; ``OSGEO4W_ROOT`` and ``MCP_FOR_QGIS_QGIS_ROOT``
#: add more.
INSTALL_GLOBS = (
    r"C:\OSGeo4W",
    r"C:\OSGeo4W64",
    r"C:\Program Files\QGIS *",
    r"C:\Program Files (x86)\QGIS *",
)

#: Variables that tell Python it is not in a virtualenv; never passed to one.
_NOT_FOR_VENV = ("PYTHONHOME", "PYTHONEXECUTABLE")

#: What Windows itself gives every process: the launcher is run with these and nothing else.
_BASELINE = frozenset({
    "ALLUSERSPROFILE", "APPDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432", "COMPUTERNAME", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "OS", "PATHEXT", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL", "PROCESSOR_REVISION", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "PUBLIC", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERDOMAIN",
    "USERNAME", "USERPROFILE", "WINDIR",
})  # fmt: skip

_MARK = "MCP_FOR_QGIS_ENV"
# bin\python3.exe only starts with PYTHONHOME set; the interpreter in sys.base_prefix stands
# alone (a virtualenv can be made on it). realpath also turns OSGeo4W's 8.3 short path
# (C:\PROGRA~1\QGIS34~1.16) into the long one. No double quote and no cmd.exe special character
# may appear in this one-liner: it passes through a batch file's %*.
_ENV_DUMP = (
    "import json,os,sys;"
    "p=os.path.join(sys.base_prefix,'python.exe');"
    "p=os.path.realpath(p if os.path.isfile(p) else sys.executable);"
    f"print('{_MARK}'+json.dumps([p,dict(os.environ)]))"
)


def _windows() -> bool:
    """Whether this is Windows (a function, so that type checkers check both branches)."""
    return sys.platform == "win32"


def _version_key(path: str) -> tuple[int, ...]:
    """Sort key: the version in a folder name such as ``QGIS 3.44.16`` (none sorts first)."""
    digits = "".join(c if c.isdigit() else " " for c in Path(path).name).split()
    return tuple(int(d) for d in digits)


def install_roots() -> list[Path]:
    """QGIS install folders on this machine (Windows), preferred first.

    ``MCP_FOR_QGIS_QGIS_ROOT`` and ``OSGEO4W_ROOT`` come first, then OSGeo4W, then the versioned
    ``QGIS x.y.z`` folders, newest version first.
    """
    roots: list[Path] = []
    if _windows():
        for name in ("MCP_FOR_QGIS_QGIS_ROOT", "OSGEO4W_ROOT"):
            value = os.environ.get(name)
            if value:
                roots.append(Path(value))
        for pattern in INSTALL_GLOBS:
            found = sorted(glob.glob(pattern), key=_version_key, reverse=True)
            roots.extend(Path(p) for p in found)
    unique = {os.path.normcase(os.path.realpath(r)): r for r in reversed(roots)}  # first wins
    return [
        r for r in roots if launcher(r) and unique.get(os.path.normcase(os.path.realpath(r))) is r
    ]


def launcher(root: Path) -> Path | None:
    """The ``python-qgis*.bat`` of an install root, if it has one."""
    for name in LAUNCHERS:
        path = root / "bin" / name
        if path.is_file():
            return path
    return None


def _venv_home(python: Path) -> Path | None:
    """The base interpreter folder of a virtualenv's ``python``, from its ``pyvenv.cfg``."""
    for cfg in (python.parent / "pyvenv.cfg", python.parent.parent / "pyvenv.cfg"):
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.strip().lower() == "home" and value.strip():
                return Path(value.strip())
    return None


def root_for(python: str) -> tuple[Path | None, bool]:
    r"""The QGIS install that ``python`` belongs to, and whether ``python`` is a virtualenv.

    ``python`` is a QGIS interpreter (``<root>\apps\Python3xx\python.exe`` or
    ``<root>\bin\python3.exe``), a launcher script (``<root>\bin\python-qgis*.bat``) or a
    virtualenv created on a QGIS interpreter. The install is ``None`` for any other Python.
    """
    path = Path(python)
    home = _venv_home(path)
    base = home if home is not None else path.parent
    for folder in (base, *base.parents):
        if launcher(folder):
            return folder, home is not None
    return None, home is not None


def _dump(command: list[str] | str, env: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Run ``command`` (it ends in the env-dump one-liner); return (python.exe, environment)."""
    proc = subprocess.run(  # noqa: S603 - QGIS's own scripts and interpreter
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    for line in proc.stdout.splitlines():
        if line.startswith(_MARK):
            exe, after = json.loads(line[len(_MARK) :])
            return str(exe), {str(k): str(v) for k, v in after.items()}
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
    raise OSError(f"{command} did not report its environment: {' | '.join(tail)}")


def _grass_env_script(root: Path) -> Path | None:
    r"""The newest ``apps\grass\grass*\etc\env.bat`` of an install, if GRASS came with it."""
    found = glob.glob(str(root / "apps" / "grass" / "grass*" / "etc" / "env.bat"))
    return Path(max(found, key=lambda p: _version_key(str(Path(p).parents[1])))) if found else None


def _with_grass(root: Path, exe: str, env: dict[str, str]) -> dict[str, str]:
    r"""Add GRASS to ``env`` the way ``qgis-ltr.bat`` and ``qgis_process-qgis*.bat`` do.

    The Python launcher leaves GRASS out, so the GRASS Processing provider would find no
    ``GISBASE`` and stay inactive. QGIS's own launchers call GRASS's ``etc\env.bat``, then put
    GRASS's ``lib`` and ``bin`` first on the saved ``PATH``; this does the same.
    """
    script = _grass_env_script(root)
    if script is None:
        return env
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    # One command-line string: cmd.exe has its own quoting rules (/s strips the outer quotes).
    command = f'"{comspec}" /d /s /c "call "{script}" >nul && "{exe}" -c "{_ENV_DUMP}""'
    try:
        _exe, after = _dump(command, env)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("could not read the GRASS environment from %s: %s", script, exc)
        return env
    gisbase = after.get("GISBASE")
    if not gisbase:
        return env
    saved = next((v for k, v in env.items() if k.upper() == "PATH"), "")
    for key in [k for k in after if k.upper() == "PATH"]:
        del after[key]
    after["PATH"] = os.pathsep.join(
        [os.path.join(gisbase, "lib"), os.path.join(gisbase, "bin"), saved]
    )
    return after


@functools.lru_cache(maxsize=8)
def _captured(bat: str) -> tuple[str, dict[str, str]]:
    """Run QGIS's launcher script; return (its python.exe, the variables it set or changed).

    The launcher starts from the system's basic variables only, so the answer does not depend
    on what this process happens to have: a virtualenv, a user's ``PYTHONPATH``, or the
    variables of another QGIS (this process may itself run on a QGIS Python).
    """
    before = {k: v for k, v in os.environ.items() if k.upper() in _BASELINE}
    exe, after = _dump([bat, "-c", _ENV_DUMP], before)
    after = _with_grass(Path(bat).parent.parent, exe, after)
    known = {k.upper(): v for k, v in before.items()}
    return exe, {k: v for k, v in after.items() if known.get(k.upper()) != v}


def _capture(bat: Path) -> tuple[str, dict[str, str]] | None:
    try:
        return _captured(str(bat))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("could not read the QGIS environment from %s: %s", bat, exc)
        return None


def environment_for(python: str) -> dict[str, str]:
    """Environment variables to set when starting ``python`` so that it can import QGIS.

    Empty when nothing is needed: Linux, macOS, or an interpreter outside any QGIS install.
    """
    if not _windows():
        return {}
    root, is_venv = root_for(python)
    bat = launcher(root) if root else None
    captured = _capture(bat) if bat else None
    if captured is None:
        return {}
    env = dict(captured[1])
    if is_venv:
        for key in [k for k in env if k.upper() in _NOT_FOR_VENV]:
            del env[key]
    return env


def interpreter(python: str) -> str:
    """The real ``python.exe`` behind a ``python-qgis*.bat`` launcher (other paths unchanged).

    ``cmd.exe`` cannot pass a multi-line ``-c`` script through a batch file, and killing a
    batch file's ``cmd.exe`` leaves its Python running. So the server starts QGIS's interpreter
    directly, with :func:`environment_for` applied.
    """
    if not _windows() or Path(python).suffix.lower() not in (".bat", ".cmd"):
        return python
    captured = _capture(Path(python))
    return captured[0] if captured else python
