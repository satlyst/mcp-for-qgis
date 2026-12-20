# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Find a Python that can run the QGIS host (``import qgis.core`` + ``mcp_for_qgis_host``).

The server itself never imports QGIS; it only probes candidate interpreters in subprocesses.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from mcp_for_qgis import hostlib, qgis_env

_PROBE = r"""
import json, sys
out = {"python": sys.executable, "python_version": sys.version.split()[0]}
try:
    from qgis.core import Qgis
    out["qgis_version"] = Qgis.version()
except Exception as exc:
    out["qgis_error"] = f"{type(exc).__name__}: {exc}"
try:
    from osgeo import gdal
    out["gdal_version"] = gdal.__version__
except Exception as exc:
    out["gdal_error"] = f"{type(exc).__name__}: {exc}"
try:
    import mcp_for_qgis_host
    out["mcp_for_qgis_host_version"] = mcp_for_qgis_host.__version__
except Exception as exc:
    out["mcp_for_qgis_host_error"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""


@dataclass
class Probe:
    """What a candidate interpreter can import."""

    python: str
    ok: bool
    info: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def candidates(explicit: str | None = None) -> list[str]:
    """Interpreters to try, most specific first (duplicates removed)."""
    found: list[str] = []
    if explicit:
        found.append(explicit)
    env = os.environ.get("MCP_FOR_QGIS_QGIS_PYTHON")
    if env:
        found.append(env)
    found.append(sys.executable)
    if sys.platform == "win32":
        # The interpreter behind each install's python-qgis*.bat; probe() and HostClient add
        # the environment the script would have set (qgis_env).
        for root in qgis_env.install_roots():
            bat = qgis_env.launcher(root)
            if bat is not None:
                found.append(qgis_env.interpreter(str(bat)))
    elif sys.platform == "darwin":
        found.extend(sorted(glob.glob("/Applications/QGIS*.app/Contents/MacOS/bin/python3")))
    else:
        for name in ("python3", "/usr/bin/python3"):
            path = shutil.which(name)
            if path:
                found.append(path)
    seen: set[str] = set()
    unique = []
    for c in found:
        key = str(Path(c))
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def probe(python: str, timeout: float = 60.0) -> Probe:
    """Run the import probe in ``python``."""
    python = qgis_env.interpreter(python)  # a .bat cannot carry the multi-line probe
    env = hostlib.with_host_path({
        **os.environ,
        **qgis_env.environment_for(python),
        "PYTHONNOUSERSITE": "1",
        "QT_QPA_PLATFORM": "offscreen",
    })  # fmt: skip
    try:
        proc = subprocess.run(  # noqa: S603 - the interpreter path is user/config supplied
            [python, "-c", _PROBE],
            stdin=subprocess.DEVNULL,  # not the server's stdin: that is the MCP stream
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Probe(python, ok=False, problems=[f"could not run: {exc}"])
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        return Probe(python, ok=False, problems=["probe failed: " + " | ".join(tail)])
    info = json.loads(lines[-1])
    problems = []
    if "qgis_error" in info:
        problems.append(f"cannot import QGIS ({info['qgis_error']})")
    if "mcp_for_qgis_host_error" in info:
        problems.append(
            "mcp-for-qgis-host is not installed for this Python "
            f"({info['mcp_for_qgis_host_error']}); "
            f"install it with: {python} -m pip install mcp-for-qgis-host"
        )
    return Probe(python, ok=not problems, info=info, problems=problems)


def find_qgis_python(explicit: str | None = None) -> tuple[str | None, list[Probe]]:
    """Return the first interpreter that passes the probe, and every probe made."""
    probes = []
    for c in candidates(explicit):
        p = probe(c)
        probes.append(p)
        if p.ok:
            return p.python, probes  # the interpreter itself, not a .bat launcher
        if explicit and c == explicit:
            break  # an explicit choice that fails should not be silently replaced
    return None, probes
