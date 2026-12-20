# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""File path checks done *before* a tool changes anything (tools must fail atomically)."""

from __future__ import annotations

import os
from pathlib import Path

from mcp_for_qgis_protocol import ToolError

_REMOTE_PREFIXES = ("/vsicurl/", "/vsis3/", "/vsigs/", "/vsiaz/", "/vsiadls/", "/vsiswift/")


def is_remote(source: str) -> bool:
    """True for URLs and GDAL virtual network paths, which cannot be checked on disk."""
    return "://" in source or source.startswith(_REMOTE_PREFIXES)


def real_key(path: str | os.PathLike[str]) -> str:
    r"""The identity of a file, for comparing two paths (never for display or for opening).

    Symbolic links are resolved. On Windows the case is folded and the separators are made
    the same as well, because ``C:/Data/A.gpkg`` (as QGIS writes it) and ``c:\data\a.gpkg``
    are one file there; so are an 8.3 short path and its long form.
    """
    return os.path.normcase(os.path.realpath(path))


def existing_file(path: str, what: str = "file") -> Path:
    """Return ``path`` as an absolute :class:`Path` if it is an existing, readable file.

    Raises:
        ToolError: ``not_found`` or ``not_a_file`` with a hint naming the nearest existing folder.
    """
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ToolError(
            f"The {what} path must be absolute, got '{path}'.",
            code="invalid_arguments",
            hint="Pass a full path such as /data/dem.tif.",
        )
    if not p.exists():
        raise ToolError(
            f"The {what} '{p}' does not exist.",
            code="not_found",
            hint=_nearest_hint(p),
        )
    if p.is_dir() and p.suffix.lower() not in (".gdb",):
        raise ToolError(f"'{p}' is a folder, not a {what}.", code="not_a_file")
    return p


def writable_target(path: str, *, suffixes: tuple[str, ...], overwrite: bool, what: str) -> Path:
    """Check that ``path`` can be written: absolute, right suffix, parent exists, no clobbering.

    Raises:
        ToolError: Describing exactly which condition failed.
    """
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ToolError(
            f"The {what} path must be absolute, got '{path}'.", code="invalid_arguments"
        )
    if p.suffix.lower() not in suffixes:
        raise ToolError(
            f"The {what} must end with one of {', '.join(suffixes)}; got '{p.name}'.",
            code="invalid_arguments",
        )
    if not p.parent.is_dir():
        raise ToolError(
            f"The folder '{p.parent}' does not exist, so the {what} cannot be written there.",
            code="not_found",
            hint=_nearest_hint(p.parent),
        )
    if p.exists() and not overwrite:
        raise ToolError(
            f"'{p}' already exists.",
            code="already_exists",
            hint="Choose a new file name, or pass overwrite=true if replacing it is intended.",
        )
    guard_write(p)
    return p


def guard_write(path: str | Path) -> Path:
    """Apply the write policy to ``path`` and note it in the change journal.

    Every writer calls this (through :func:`writable_target` or directly) just before writing.

    Raises:
        ToolError: ``path_not_allowed`` or ``protected_layer``
            (see :mod:`mcp_for_qgis_host.policy`).
    """
    from mcp_for_qgis_host import journal, policy

    p = Path(path).expanduser()
    policy.current().check_write(p)
    journal.note_file(p, existed=p.exists())
    return p


def _nearest_hint(p: Path) -> str:
    parent = p.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return f"The nearest existing folder is '{parent}'."
