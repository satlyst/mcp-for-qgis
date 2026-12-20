# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""3D views for map.render_3d: build the scene spec and render it in a child process.

The host runs QGIS with the offscreen Qt platform, where a 3D render never finishes, and a
broken OpenGL display kills the process outright (docs/research/layout-atlas-themes-3d-
research.md). The child (``python -m mcp_for_qgis_host.scene3d``) runs under Xvfb with software
OpenGL, has a timeout, and only ever writes one PNG.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from mcp_for_qgis_host import waiting
from mcp_for_qgis_host.refs import transform_box
from mcp_for_qgis_host.scene3d import FOV_DEG
from mcp_for_qgis_protocol import ToolError

#: Memory layers are written here as GeoPackages so the child can open them.
MEMORY_PROVIDERS = ("memory",)
#: Space around the extent when the camera distance is worked out (fraction).
VIEW_PAD = 1.1
#: Longest wait for one render, in seconds: the host does nothing else meanwhile.
MAX_TIMEOUT = 600.0


def layer_spec(layer: Any, folder: Path) -> dict[str, Any]:
    """How the child opens ``layer``: its source, provider and style.

    Memory layers live only in this process, so they are copied to a GeoPackage first.
    """
    from qgis.core import QgsRasterLayer, QgsVectorFileWriter, QgsVectorLayer
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    layer.exportNamedStyle(doc)
    source, provider = layer.source(), layer.providerType()
    if isinstance(layer, QgsVectorLayer) and provider in MEMORY_PROVIDERS:
        target = folder / f"layer{len(list(folder.glob('*.gpkg')))}.gpkg"
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        from mcp_for_qgis_host.export import write_vector

        written = write_vector(layer, str(target), options, uses=[layer])
        if written[0] != QgsVectorFileWriter.WriterError.NoError:
            raise ToolError(f"Could not copy memory layer '{layer.name()}' for the 3D view: "
                            f"{written[1]}", code="io_error")  # fmt: skip
        source, provider = str(target), "ogr"
    elif not isinstance(layer, (QgsRasterLayer, QgsVectorLayer)):
        raise ToolError(f"'{layer.name()}' cannot be draped in a 3D view (only raster and "
                        "vector layers).", code="invalid_arguments")  # fmt: skip
    return {
        "source": source,
        "provider": provider,
        "name": layer.name(),
        "kind": "raster" if isinstance(layer, QgsRasterLayer) else "vector",
        "qml": doc.toString(),
    }


def camera_distance(extent: Any, width: int, height: int) -> float:
    """Distance at which the whole extent fits the view (QGIS's 45° vertical field of view)."""
    half = math.tan(math.radians(FOV_DEG / 2))
    aspect = width / height
    return VIEW_PAD * max(extent.width() / (2 * half * aspect), extent.height() / (2 * half))


def mean_elevation(dem: Any, extent: Any, crs: Any) -> float:
    """Mean DEM value over ``extent`` (in ``crs``), from a sample."""
    rect = transform_box(extent, crs, dem.crs(), what="view extent")
    rect = rect.intersect(dem.extent())
    if rect.isEmpty():
        raise ToolError(f"The DEM '{dem.name()}' does not cover the extent.",
                        code="invalid_arguments")  # fmt: skip
    stats = dem.dataProvider().bandStatistics(1, extent=rect, sampleSize=250_000)
    return float(stats.mean) if math.isfinite(stats.mean) else 0.0


def package_paths() -> list[str]:
    """Folders a child Python needs on its path: both ``mcp_for_qgis_*`` packages and ``qgis``.

    A plugin installed from a zip keeps both in its own ``lib`` folder, which only the
    running QGIS has on ``sys.path``: the child must be told.
    """
    import mcp_for_qgis_host
    import mcp_for_qgis_protocol

    found: list[str] = []
    for package in (mcp_for_qgis_host, mcp_for_qgis_protocol):
        folder = str(Path(package.__file__ or "").resolve().parents[1])
        if folder not in found:
            found.append(folder)
    # QGIS Desktop for Windows and macOS keeps the ``qgis`` package in a folder of its own,
    # which it puts on ``sys.path`` itself: a new Python does not know it. (On Linux it is in
    # the system's site packages, which every Python there has.)
    import qgis

    home = Path(qgis.__file__ or "").resolve().parents[1]
    if home.name not in ("site-packages", "dist-packages") and str(home) not in found:
        found.append(str(home))
    return found


#: What to do when the computer's OpenGL cannot draw 3D scenes, per platform.
GL_HINT = {
    "win32": "3D views need a graphics driver with OpenGL 3.3. Servers and virtual machines "
    "often have none: run QGIS on a computer with a graphics card driver, or install a "
    "software OpenGL (Mesa for Windows). 2D maps (map.render, layouts) are not affected.",
    "darwin": "3D views need OpenGL 3.3; check the graphics driver. 2D maps are not affected.",
    "linux": "3D views need OpenGL 3.3: install Mesa (apt install libgl1-mesa-dri) and Xvfb, "
    "or run with a display. 2D maps (map.render, layouts) are not affected.",
}


def launcher() -> tuple[list[str], dict[str, str]]:
    """The command prefix and environment for a child that can use OpenGL.

    Linux and other X11 systems: Xvfb with software OpenGL when ``xvfb-run`` exists, else the
    current X display. Windows and macOS: Qt's own platform plugin, which has OpenGL.

    Raises:
        ToolError: ``gl_unavailable`` when no display can be had.
    """
    env = dict(os.environ)
    inherited = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([*package_paths(), *inherited])
    native_gl = sys.platform in ("win32", "cygwin", "darwin")
    if native_gl:
        # Not the host's own setting: it may run offscreen, where a 3D render never finishes.
        env.pop("QT_QPA_PLATFORM", None)
        return [], env
    return _x11_launcher(env)


def _x11_launcher(env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    env["QT_QPA_PLATFORM"] = "xcb"
    env.pop("WAYLAND_DISPLAY", None)
    xvfb = shutil.which("xvfb-run")
    if xvfb:
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        return [xvfb, "-a", "-s", "-screen 0 1920x1080x24"], env
    if env.get("DISPLAY"):
        return [], env
    raise ToolError(
        "3D views need OpenGL: this host has no display and xvfb-run is not installed.",
        code="gl_unavailable",
        hint="Install Xvfb (Debian/Ubuntu: apt install xvfb) or run the host with a display.",
    )


def python() -> str:
    """A Python interpreter that can import this package (QGIS builds name it otherwise)."""
    name = os.path.basename(sys.executable).lower()
    if name.startswith("python"):
        return sys.executable
    if sys.platform == "win32":
        # QGIS Desktop's own python.exe (apps\Python3xx); "python3" on PATH is usually the
        # Microsoft Store stub or another Python that cannot import qgis.
        for folder in (sys.exec_prefix, sys.base_exec_prefix):
            exe = os.path.join(folder, "python.exe")
            if os.path.isfile(exe):
                return exe
    return shutil.which("python3") or sys.executable


def run(spec: dict[str, Any], folder: Path, timeout: float, layers: Iterable[Any] = ()) -> float:
    """Render ``spec`` in a child process; return the render time in seconds.

    In QGIS Desktop the wait for the child keeps the window responsive
    (:mod:`mcp_for_qgis_host.waiting`); cancelling it kills the child.

    Args:
        spec: The scene (see :mod:`mcp_for_qgis_host.scene3d`).
        folder: Scratch folder for the spec file.
        timeout: Seconds to wait; more than ``MAX_TIMEOUT`` is cut to it.
        layers: The project layers in the scene (removing one while it renders fails the call).

    Raises:
        ToolError: ``invalid_arguments`` for a timeout that is not positive,
            ``render_timeout``, ``gl_unavailable`` when the render drew nothing (no usable
            OpenGL), or ``render_failed`` with the child's message; in QGIS
            Desktop also ``cancelled``, ``layer_removed`` or ``project_closed``.
    """
    if not timeout > 0:  # also refuses NaN
        raise ToolError("timeout must be a positive number of seconds.", code="invalid_arguments")
    timeout = min(float(timeout), MAX_TIMEOUT)
    prefix, env = launcher()
    spec_path = folder / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    cmd = [
        *prefix,
        python(),
        "-X",
        "faulthandler",
        "-m",
        "mcp_for_qgis_host.scene3d",
        str(spec_path),
    ]
    # its own process group: on timeout xvfb-run, Xvfb and QGIS all go, none is orphaned
    proc = subprocess.Popen(  # noqa: S603 - our interpreter, module and spec path
        cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        # Never the host's own stdin (the protocol pipe). On Windows a child that inherits a
        # pipe on which its parent is waiting to read stalls as soon as it looks at it.
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )  # fmt: skip
    try:
        # communicate() only reads pipes: safe on a plain thread while the GUI thread waits.
        stdout, stderr = waiting.in_thread(
            "the 3D render",
            lambda: proc.communicate(timeout=timeout),
            layers=layers,
            cancel=lambda: _signal_group(proc),
        )
    except subprocess.TimeoutExpired as exc:
        _kill(proc)
        raise ToolError(
            f"The 3D render did not finish in {timeout:g} s.",
            code="render_timeout",
            hint="Use a smaller image or extent"
            + (", or raise timeout." if timeout < MAX_TIMEOUT else "."),
        ) from exc
    report = None
    for line in reversed(stdout.splitlines()):
        if line.startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                continue
            break
    if report is not None and report.get("code") == "gl_unavailable":
        raise ToolError(
            f"The 3D render failed: {report.get('error')}.",
            code="gl_unavailable",
            hint=GL_HINT.get(sys.platform, GL_HINT["linux"]),
        )
    if report is None or not report.get("ok"):
        # xvfb-run sends the program's stderr to stdout: look in both
        output = f"{stdout}\n{stderr}"
        detail = (report or {}).get("error") or _tail(output) or f"exit {proc.returncode}"
        raise ToolError(
            f"The 3D render failed: {detail}",
            code="render_failed",
            details={
                "exit_code": proc.returncode,
                "output": _crash(output),
            },
        )
    return float(report.get("seconds", 0.0))


def _signal_group(proc: subprocess.Popen[str]) -> None:
    """Kill the child and everything it started; does not wait."""
    import signal

    try:
        if sys.platform == "win32":
            # No process groups. A venv's python.exe is a launcher whose job object takes
            # the real interpreter (QGIS) down with it.
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # PermissionError: already gone (Windows)
        pass


def _kill(proc: subprocess.Popen[str]) -> None:
    _signal_group(proc)
    proc.communicate()


def scratch() -> Path:
    """A private folder for one render; the caller removes it."""
    return Path(tempfile.mkdtemp(prefix="mcp-for-qgis-3d-"))


def _crash(text: str) -> str:
    """The child's output from a fatal error on (else its end), without the module list."""
    start = text.find("Fatal Python error")
    part = text[start:] if start >= 0 else text[-2000:]
    return part.split("Extension modules:")[0][:4000]


def _tail(text: str, lines: int = 3) -> str:
    """The end of the child's stderr; for a crash, the fault and the innermost frames."""
    keep = [ln.strip() for ln in text.splitlines() if ln.strip() and "proj_create" not in ln]
    fault = next((i for i, ln in enumerate(keep) if ln.startswith("Fatal Python error")), None)
    if fault is not None:
        return " | ".join(keep[fault : fault + 6])
    return " | ".join(keep[-lines:])
