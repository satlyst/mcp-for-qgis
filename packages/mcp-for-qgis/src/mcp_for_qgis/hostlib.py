# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The copy of the QGIS host that the server wheel carries.

A released server is installed into its own environment (``uvx mcp-for-qgis``, ``pip``), where
QGIS's Python cannot see ``mcp_for_qgis_host``. The wheel therefore ships the host and the
protocol in ``_hostlib``, a folder that holds nothing else, and the server puts that folder on
the ``PYTHONPATH`` of every QGIS Python it starts. The server still never imports the host
(ADR-0012, ADR-0032).

A development checkout has no ``_hostlib`` next to this file: there the host is installed in
the same virtual environment, which is built on QGIS's Python.
"""

from __future__ import annotations

import os
from pathlib import Path


def bundled() -> Path | None:
    """The folder with the bundled host, or ``None`` in a development checkout."""
    folder = Path(__file__).resolve().parent / "_hostlib"
    if (folder / "mcp_for_qgis_host" / "__init__.py").is_file():
        return folder
    return None


def with_host_path(env: dict[str, str]) -> dict[str, str]:
    """Return ``env`` with the bundled host first on ``PYTHONPATH`` (unchanged without one).

    The bundled copy comes first so that the host always matches this server's version, even
    when an older ``mcp-for-qgis-host`` is installed for that Python.
    """
    folder = bundled()
    if folder is None:
        return env
    current = env.get("PYTHONPATH", "")
    parts = [str(folder), *(p for p in current.split(os.pathsep) if p and p != str(folder))]
    return {**env, "PYTHONPATH": os.pathsep.join(parts)}
