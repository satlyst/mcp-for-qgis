# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Headless QGIS bootstrap: start and stop a GUI-less ``QgsApplication``."""

from __future__ import annotations

import os
import platform
import sys
from typing import Any

from mcp_for_qgis_host import __version__

_APP: Any = None

# Cloud-optimised GDAL defaults: without them every /vsicurl/ open lists the remote "folder" and
# small range requests are not merged. Measured 4-7x faster remote reads. Users' values win.
# No CPL_VSIL_CURL_ALLOWED_EXTENSIONS: a fixed list broke /vsizip//vsicurl/ and signed URLs.
GDAL_DEFAULTS = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "GDAL_HTTP_MULTIPLEX": "YES",
    "GDAL_HTTP_VERSION": "2",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "VSI_CACHE": "TRUE",
    "GDAL_CACHEMAX": "512",
}
_PROCESSING_READY = False
PROFILE_ENV = "MCP_FOR_QGIS_QGIS_PROFILE"


def profile_root() -> str | None:
    """Where QGIS keeps settings, saved connections and ``qgis-auth.db`` for this host.

    ``MCP_FOR_QGIS_QGIS_PROFILE`` chooses: ``default`` (unset) is the user's QGIS Desktop profile,
    as ``qgis_process`` uses, so connections and auth configurations made in QGIS Desktop work
    here and connections saved by an agent appear in QGIS Desktop. ``isolated`` is a private
    profile for MCP for QGIS; an absolute folder is used as the profiles root. Returns the root
    folder (holding ``profiles/default``), or None for QGIS's own default.

    Raises:
        ValueError: For a value that is none of these.
    """
    choice = os.environ.get(PROFILE_ENV, "").strip()
    if choice in ("", "default"):
        return os.environ.get("QGIS_CUSTOM_CONFIG_PATH") or None
    if choice == "isolated":
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "share"
        )
        return os.path.join(base, "mcp-for-qgis", "qgis")
    if os.path.isabs(choice):
        return choice
    raise ValueError(
        f"{PROFILE_ENV} must be 'default', 'isolated' or an absolute folder; got {choice!r}."
    )


def _select_profile() -> None:
    """Point QGIS at the chosen profile before ``QgsApplication`` exists.

    Without the application names, headless QGIS wrote its settings to
    ``~/.local/share/profiles/default/Unknown Organization.ini``: it could not see any saved
    database connection. ``QgsApplication``'s ``profileFolder`` argument is overridden by
    ``initQgis()``; ``QGIS_CUSTOM_CONFIG_PATH`` moves settings and the auth database together.
    """
    from qgis.core import QgsApplication
    from qgis.PyQt.QtCore import QCoreApplication

    root = profile_root()
    if root:
        os.makedirs(root, exist_ok=True)
        os.environ["QGIS_CUSTOM_CONFIG_PATH"] = root
    QCoreApplication.setOrganizationName(QgsApplication.QGIS_ORGANIZATION_NAME)
    QCoreApplication.setOrganizationDomain(QgsApplication.QGIS_ORGANIZATION_DOMAIN)
    QCoreApplication.setApplicationName(QgsApplication.QGIS_APPLICATION_NAME)


def start_qgis() -> Any:
    """Start QGIS without a GUI (idempotent) and return the ``QgsApplication``.

    Uses the ``offscreen`` Qt platform so it works on servers without a display. Honours
    ``QGIS_PREFIX_PATH`` when QGIS is installed somewhere non-standard.
    """
    global _APP  # noqa: PLW0603 - one QgsApplication per process, by QGIS design
    if _APP is not None:
        return _APP
    if "qgis.core" in sys.modules:
        from qgis.core import QgsApplication

        running = QgsApplication.instance()
        if isinstance(running, QgsApplication):  # QGIS Desktop (the plugin): use it as it is
            _APP = running
            return running
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    for key, value in GDAL_DEFAULTS.items():
        os.environ.setdefault(key, value)
    from qgis.core import QgsApplication

    prefix = os.environ.get("QGIS_PREFIX_PATH")
    if prefix:
        QgsApplication.setPrefixPath(prefix, True)
    _select_profile()
    app = QgsApplication([], False)
    app.initQgis()
    _APP = app
    return app


def ensure_processing() -> Any:
    """Initialise the Processing framework once and return the algorithm registry.

    Loads every installed provider (native, GDAL, GRASS, ...). Takes about 0.3 s, so it runs on
    first use rather than at host start.
    """
    global _PROCESSING_READY  # noqa: PLW0603 - Processing is process-global in QGIS
    start_qgis()
    from qgis.core import QgsApplication

    if not _PROCESSING_READY:
        plugins = os.path.join(QgsApplication.pkgDataPath(), "python", "plugins")
        if os.path.isdir(plugins) and plugins not in sys.path:
            sys.path.append(plugins)
        from processing.core.Processing import Processing

        Processing.initialize()
        from mcp_for_qgis_host.hydro.provider import register

        register()
        ready_grass()
        _PROCESSING_READY = True
    return QgsApplication.processingRegistry()


#: Times GRASS is asked again when QGIS's first check of it found nothing.
GRASS_RETRIES = 2


def grass_utils() -> Any:
    """QGIS's GRASS helper class (``GrassUtils``, ``Grass7Utils`` before QGIS 3.36), or None."""
    import importlib

    for module, name in (
        ("grassprovider.grass_utils", "GrassUtils"),
        ("grassprovider.Grass7Utils", "Grass7Utils"),
    ):
        try:
            return getattr(importlib.import_module(module), name)
        except (ImportError, AttributeError):
            continue
    return None


def ready_grass() -> bool:
    """Make sure QGIS knows GRASS works when it does; True if GRASS answered.

    QGIS checks GRASS by running ``grass -v``. On a fresh Windows machine (CI) the first such
    run in a QGIS process gave nothing usable and the next ones worked. QGIS 3 checks once,
    while Processing starts, and then has no GRASS algorithm for the whole session; QGIS 4
    checks when a GRASS algorithm first runs, which then fails. So when QGIS has no GRASS
    version yet, GRASS is asked again (``GRASS_RETRIES`` times), and a GRASS provider that
    came up empty is reloaded. Costs nothing when QGIS already found GRASS, and nothing
    without a GRASS provider.
    """
    from qgis.core import QgsApplication

    provider = QgsApplication.processingRegistry().providerById("grass")
    utils = grass_utils()
    if provider is None or utils is None or not hasattr(utils, "installedVersion"):
        return False
    if getattr(utils, "version", None):
        return True
    for _ in range(GRASS_RETRIES):
        try:
            if utils.installedVersion(True):
                break
        except Exception:  # QGIS's own check failing is reported by system.diagnose
            return False
    else:
        return False
    if not provider.algorithms():
        provider.refreshAlgorithms()
    return True


def stop_qgis() -> None:
    """Shut QGIS down cleanly (idempotent)."""
    global _APP, _PROCESSING_READY  # noqa: PLW0603
    _PROCESSING_READY = False
    if _APP is None:
        return
    from qgis.core import QgsProject

    QgsProject.instance().clear()
    _APP.exitQgis()
    _APP = None


def host_info(mode: str) -> dict[str, Any]:
    """Facts about this host for ``host.hello``."""
    from osgeo import gdal
    from qgis.core import Qgis

    return {
        "name": "mcp-for-qgis-host",
        "version": __version__,
        "mode": mode,
        "qgis_version": Qgis.version(),
        "qgis_version_int": Qgis.versionInt(),
        "gdal_version": gdal.__version__,
        "python_version": platform.python_version(),
        "platform": sys.platform,
        "pid": os.getpid(),
        "qgis_profile": _profile_dir(),
    }


def _profile_dir() -> str:
    from qgis.core import QgsApplication

    return str(QgsApplication.qgisSettingsDirPath())
