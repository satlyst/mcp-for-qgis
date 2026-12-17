# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""System toolset: diagnose the QGIS installation this host runs on.

The stress benchmark lost hours to environment problems that no tool reported: a NumPy built
for another ABI, PyQt shadowed by a pip copy, GRASS without its binaries, slow remote reads.
Each check here says what is wrong and how to fix it.
"""

from __future__ import annotations

import os
import shutil
import site
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from orogen_protocol import Severity, ToolResult, Toolset, tool
from orogen_qgis import runtime

Status = Literal["ok", "warn", "fail", "skip"]

#: Providers an analysis agent relies on, and what is lost without them.
EXPECTED_PROVIDERS = {
    "native": "the core QGIS algorithms",
    "gdal": "raster warping, clipping, terrain and format conversion",
    "grass": "hydrology (r.watershed), many raster and vector tools",
}
#: GDAL drivers and what they read.
KEY_DRIVERS = {
    "GTiff": "GeoTIFF",
    "COG": "Cloud-Optimised GeoTIFF output",
    "GPKG": "GeoPackage",
    "netCDF": "NetCDF climate and ocean data",
    "HDF5": "HDF5 (many satellite products)",
    "PostgreSQL": "PostGIS",
    "OpenFileGDB": "Esri file geodatabases",
}
#: Free space below this in the temp folder is a warning.
MIN_FREE_BYTES = 2 * 1024**3
#: A small public Cloud-Optimised GeoTIFF used to test remote reads.
REMOTE_TEST = (
    "/vsicurl/https://copernicus-dem-30m.s3.amazonaws.com/"
    "Copernicus_DSM_COG_10_N30_00_E079_00_DEM/Copernicus_DSM_COG_10_N30_00_E079_00_DEM.tif"
)


@dataclass
class Check:
    """One diagnostic check.

    Args:
        name: What was checked.
        status: ok, warn, fail or skip.
        detail: What was found.
        fix: How to fix it (warn and fail only).
    """

    name: str
    status: Status
    detail: str
    fix: str = ""


@dataclass
class Diagnosis:
    """The state of the QGIS installation.

    Args:
        ok: True when no check failed.
        versions: QGIS, GDAL, PROJ, Qt, Python and NumPy versions.
        providers: Processing providers with algorithm counts.
        checks: Every check, failures first.
    """

    ok: bool
    versions: dict[str, str]
    providers: dict[str, int] = field(default_factory=dict)
    checks: list[Check] = field(default_factory=list)


class SystemToolset(Toolset):
    """Diagnostics."""

    name = "system"
    description = "Diagnose the QGIS installation: providers, GDAL/NumPy/PyQt, PROJ, disk, network."

    @tool(read_only=True, idempotent=True)
    def diagnose(self, *, network: bool = False) -> ToolResult[Diagnosis]:
        """Check the QGIS installation and report problems with fixes.

        Run this when tools fail in ways that look environmental (missing algorithms, import
        errors, slow or failing remote reads).

        Args:
            network: Also time a read of a public Cloud-Optimised GeoTIFF over HTTPS.
        """
        checks: list[Check] = []
        diagnosis = Diagnosis(ok=True, versions=_versions())
        checks.append(_pyqt_check())
        checks.append(_numpy_check())
        diagnosis.providers, provider_checks = _provider_checks()
        checks.extend(provider_checks)
        checks.append(_proj_check())
        checks.append(_driver_check())
        checks.append(_disk_check())
        checks.append(_network_check() if network else Check(
            "remote reads", "skip", "Not tested (pass network=true)."))  # fmt: skip
        order = {"fail": 0, "warn": 1, "ok": 2, "skip": 3}
        diagnosis.checks = sorted(checks, key=lambda c: order[c.status])
        diagnosis.ok = not any(c.status == "fail" for c in checks)
        result: ToolResult[Diagnosis] = ToolResult(data=diagnosis)
        for check in checks:
            if check.status in ("fail", "warn"):
                result.warn(
                    "environment_problem",
                    f"{check.name}: {check.detail} {check.fix}".strip(),
                    Severity.CRITICAL if check.status == "fail" else Severity.WARNING,
                    check=check.name,
                )
        return result


def _versions() -> dict[str, str]:
    from osgeo import gdal, osr
    from qgis.core import Qgis
    from qgis.PyQt.QtCore import QT_VERSION_STR

    out = {
        "qgis": str(Qgis.version()),
        "gdal": str(gdal.__version__),
        "proj": f"{osr.GetPROJVersionMajor()}.{osr.GetPROJVersionMinor()}."
        f"{osr.GetPROJVersionMicro()}",
        "qt": str(QT_VERSION_STR),
        "python": sys.version.split()[0],
    }
    try:
        import numpy

        out["numpy"] = str(numpy.__version__)
    except ImportError:
        out["numpy"] = "missing"
    return out


def _pyqt_check() -> Check:
    from qgis.PyQt import QtCore

    path = os.path.realpath(QtCore.__file__ or "")
    user_site = site.getusersitepackages() if hasattr(site, "getusersitepackages") else ""
    shadow = ""
    if user_site and os.path.isdir(os.path.join(user_site, "PyQt5")):
        shadow = os.path.join(user_site, "PyQt5")
    if user_site and os.path.normcase(path).startswith(
        os.path.normcase(os.path.realpath(user_site))
    ):
        return Check(
            "PyQt",
            "fail",
            f"QGIS is using a pip-installed PyQt from {path}, not the one QGIS was built with.",
            "Run with PYTHONNOUSERSITE=1 or uninstall the user PyQt5 (pip uninstall PyQt5).",
        )
    if shadow and site.ENABLE_USER_SITE:
        return Check(
            "PyQt",
            "warn",
            f"A pip PyQt5 in {shadow} can shadow QGIS's PyQt in other Python sessions.",
            "Orogen sets PYTHONNOUSERSITE=1 for its hosts; scripts you run yourself need it too.",
        )
    return Check("PyQt", "ok", f"QGIS's own PyQt ({path}).")


def _numpy_check() -> Check:
    try:
        import numpy
    except ImportError:
        return Check(
            "NumPy",
            "fail",
            "NumPy is not importable; raster calculator, GDAL arrays and many plugins need it.",
            "Install the NumPy that matches QGIS's Python (e.g. apt install python3-numpy).",
        )
    try:
        from osgeo import gdal_array

        gdal_array.OpenArray(numpy.zeros((2, 2), dtype="uint8"))
    except Exception as exc:
        return Check(
            "NumPy",
            "fail",
            f"GDAL cannot use NumPy {numpy.__version__} ({numpy.__file__}): {exc}",
            "A NumPy built for another ABI is shadowing the system one; remove it from "
            "~/.local or the virtual environment, or reinstall GDAL's Python bindings.",
        )
    return Check("NumPy", "ok", f"NumPy {numpy.__version__} works with GDAL.")


def _provider_checks() -> tuple[dict[str, int], list[Check]]:
    try:
        registry = runtime.ensure_processing()
    except Exception as exc:
        failed = Check(
            "Processing",
            "fail",
            f"Processing failed to start: {exc}",
            "Check that the QGIS Python plugins folder (processing) is installed.",
        )
        return {}, [failed]
    counts = {p.id(): len(p.algorithms()) for p in registry.providers() if p.isActive()}
    checks = []
    for pid, use in EXPECTED_PROVIDERS.items():
        if counts.get(pid):
            continue
        checks.append(
            Check(
                f"provider {pid}",
                "warn",
                f"The {pid} Processing provider is missing or inactive: no {use}.",
                _provider_fix(pid),
            )
        )
    if counts.get("grass"):
        checks.append(_grass_check())
    total = sum(counts.values())
    checks.append(Check("Processing", "ok", f"{total} algorithms from {len(counts)} providers."))
    return {k: v for k, v in sorted(counts.items()) if v}, checks


def _provider_fix(pid: str) -> str:
    if pid == "grass":
        return "Install GRASS GIS (e.g. apt install grass) and enable the GRASS provider."
    if pid == "gdal":
        return "Reinstall QGIS; the GDAL provider ships with the processing plugin."
    return "Reinstall QGIS."


def _grass_check() -> Check:
    utils: Any = None
    for module, name in (
        ("grassprovider.grass_utils", "GrassUtils"),
        ("grassprovider.Grass7Utils", "Grass7Utils"),
    ):
        try:
            utils = getattr(__import__(module, fromlist=[name]), name)
            break
        except (ImportError, AttributeError):
            continue
    if utils is None:
        return Check("GRASS", "skip", "Could not inspect the GRASS provider.")
    binary = None
    for attr in ("grassBin", "grassPath"):
        if hasattr(utils, attr):
            try:
                binary = getattr(utils, attr)()
            except Exception:
                binary = None
            if binary:
                break
    version = None
    problem = ""
    if hasattr(utils, "installedVersion"):
        try:
            version = utils.installedVersion()
        except Exception as exc:  # shown below: QGIS's own message says only "not found"
            problem = f"{type(exc).__name__}: {exc}"
    if not binary or not version:
        detail = (
            "The GRASS provider lists algorithms but no working GRASS installation was found, "
            "so every grass: algorithm will fail."
        )
        if problem:
            detail += f" QGIS's GRASS check raised {problem}."
        if binary:  # QGIS only says it failed: show what GRASS itself said
            detail += f" Running '{binary} -v': {_run_tail([str(binary), '-v'])}"
            detail += f" QGIS's GRASS check run again: {_again(utils)}."
        else:
            detail += f" GISBASE is {os.environ.get('GISBASE') or 'not set'}."
        return Check(
            "GRASS",
            "fail",
            detail,
            "Install GRASS GIS (e.g. apt install grass) matching this QGIS; on Windows, GRASS "
            "comes with the QGIS installer.",
        )
    return Check("GRASS", "ok", f"GRASS {version} at {binary}.")


def _again(utils: Any) -> str:
    """QGIS's GRASS version check once more, forced to run GRASS (for the diagnosis)."""
    import traceback

    try:
        return repr(utils.installedVersion(True))
    except Exception as exc:
        where = traceback.extract_tb(exc.__traceback__)[-1]
        return f"{type(exc).__name__}: {exc} (at {where.filename}:{where.lineno})"


def _run_tail(command: list[str], lines: int = 4) -> str:
    """How a diagnostic command answers: exit code, first lines, and how its output decodes.

    QGIS's GRASS check reads the output in Python's text mode and treats any error as "no
    GRASS", so whether it decodes that way is shown too. Never raises.
    """
    import locale
    import subprocess

    try:
        done = subprocess.run(  # noqa: S603 - GRASS's own launcher, found by QGIS
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run it ({exc})"
    raw = done.stdout or b""
    encoding = locale.getpreferredencoding(False)
    try:
        raw.decode(encoding)
        decoding = f"decodes as {encoding}"
    except UnicodeDecodeError as exc:
        bad = raw[max(0, exc.start - 20) : exc.end + 20]
        decoding = f"does NOT decode as {encoding} ({exc.reason} near {bad!r})"
    text = raw.decode(encoding, errors="replace")
    out = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return (
        f"exit {done.returncode}, {len(raw)} bytes that {decoding}, "
        f"first lines: {' | '.join(out[:lines]) or '(none)'}"
    )


def _proj_check() -> Check:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
    )

    crs = QgsCoordinateReferenceSystem("EPSG:32644")
    if not crs.isValid():
        return Check(
            "PROJ",
            "fail",
            "EPSG:32644 is not recognised: the PROJ database (proj.db) was not found.",
            "Set PROJ_DATA (or PROJ_LIB) to the folder holding proj.db.",
        )
    tr = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), crs,
                                QgsProject.instance())  # fmt: skip
    p = tr.transform(QgsPointXY(81.0, 30.0))
    if abs(p.x() - 500000) > 1:
        return Check("PROJ", "fail", f"A test transform is wrong (x={p.x():.1f}, expected 500000).",
                     "Reinstall PROJ.")  # fmt: skip
    return Check("PROJ", "ok", "CRS database and transforms work.")


def _driver_check() -> Check:
    from osgeo import gdal

    missing = [f"{name} ({use})" for name, use in KEY_DRIVERS.items()
               if gdal.GetDriverByName(name) is None]  # fmt: skip
    count = gdal.GetDriverCount()
    if missing:
        return Check(
            "GDAL drivers",
            "warn",
            f"{count} drivers; missing: {', '.join(missing)}.",
            "Install a GDAL build with these drivers if you need those formats.",
        )
    return Check("GDAL drivers", "ok", f"{count} drivers, including all common formats.")


#: The variable that moves QGIS's temp folder (Qt reads TMP, then TEMP, on Windows).
TEMP_VARIABLE = "TMP" if os.name == "nt" else "TMPDIR"


def _disk_check() -> Check:
    # QGIS writes temporary outputs under QDir.tempPath() (TMPDIR; TMP or TEMP on Windows).
    # Python's tempfile silently falls back to another folder when that one is unusable, so
    # it cannot be used to check this.
    from qgis.PyQt.QtCore import QDir

    var = TEMP_VARIABLE
    folder = QDir.tempPath() or os.environ.get(var) or tempfile.gettempdir()
    if not os.path.isdir(folder):
        return Check(
            "temp folder",
            "fail",
            f"QGIS's temp folder {folder} does not exist ({var}).",
            f"Set {var} to an existing, writable folder.",
        )
    try:
        free = shutil.disk_usage(folder).free
    except OSError as exc:
        return Check("temp folder", "fail", f"{folder} is not usable: {exc}",
                     f"Set {var} to a writable folder.")  # fmt: skip
    gib = free / 1024**3
    try:  # a real write: os.access says yes for any folder on Windows
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError:
        return Check("temp folder", "fail", f"{folder} is not writable.",
                     f"Set {var} to a writable folder.")  # fmt: skip
    if free < MIN_FREE_BYTES:
        return Check(
            "temp folder",
            "warn",
            f"Only {gib:.1f} GiB free in {folder}; temporary Processing outputs may fail.",
            f"Free space or set {var} to a larger disk.",
        )
    return Check("temp folder", "ok", f"{gib:.0f} GiB free in {folder}.")


def _network_check() -> Check:
    from osgeo import gdal

    started = time.monotonic()
    try:
        gdal.UseExceptions()
        ds = gdal.Open(REMOTE_TEST)
        band = ds.GetRasterBand(1)
        band.ReadRaster(0, 0, 256, 256)
        ds = None
    except Exception as exc:
        return Check(
            "remote reads",
            "fail",
            f"Could not read a public COG over HTTPS: {exc}",
            "Check internet access, proxies (GDAL_HTTP_PROXY / HTTPS_PROXY) and that GDAL "
            "was built with curl.",
        )
    elapsed = time.monotonic() - started
    status: Status = "ok" if elapsed < 10 else "warn"
    unset = [k for k in runtime.GDAL_DEFAULTS if not os.environ.get(k)]
    detail = f"Read a 256x256 block of a remote COG in {elapsed:.1f} s."
    fix = ""
    if status == "warn":
        fix = "Slow network or proxy; large remote reads will be slow."
    if unset:
        status = "warn"
        fix = (fix + " " if fix else "") + f"GDAL cloud options not set: {', '.join(unset)}."
    return Check("remote reads", status, detail, fix)
