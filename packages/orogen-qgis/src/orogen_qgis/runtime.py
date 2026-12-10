# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Headless QGIS bootstrap: start and stop a GUI-less ``QgsApplication``."""

from __future__ import annotations

import os
import platform
import sys
from typing import Any

from orogen_qgis import __version__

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


def start_qgis() -> Any:
    """Start QGIS without a GUI (idempotent) and return the ``QgsApplication``.

    Uses the ``offscreen`` Qt platform so it works on servers without a display. Honours
    ``QGIS_PREFIX_PATH`` when QGIS is installed somewhere non-standard.
    """
    global _APP  # noqa: PLW0603 - one QgsApplication per process, by QGIS design
    if _APP is not None:
        return _APP
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    for key, value in GDAL_DEFAULTS.items():
        os.environ.setdefault(key, value)
    from qgis.core import QgsApplication

    prefix = os.environ.get("QGIS_PREFIX_PATH")
    if prefix:
        QgsApplication.setPrefixPath(prefix, True)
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
        from orogen_qgis.hydro.provider import register

        register()
        _PROCESSING_READY = True
    return QgsApplication.processingRegistry()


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
        "name": "orogen-qgis",
        "version": __version__,
        "mode": mode,
        "qgis_version": Qgis.version(),
        "qgis_version_int": Qgis.versionInt(),
        "gdal_version": gdal.__version__,
        "python_version": platform.python_version(),
        "platform": sys.platform,
        "pid": os.getpid(),
    }
