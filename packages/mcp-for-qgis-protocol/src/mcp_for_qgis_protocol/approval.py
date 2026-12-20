# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""What a tool call can do, judged from the tool's labels *and* its arguments.

A tool's ``read_only`` and ``destructive`` labels are fixed, but some arguments change what a
call does: ``layers.export`` is harmless until ``overwrite=true`` replaces a file, and
``map.render`` reads until ``path`` makes it write one. The server's permission gate and the
QGIS Desktop plugin both decide with these functions, so they cannot disagree.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

#: Arguments that, when true, let a call replace or throw away existing data.
OVERWRITE_ARGUMENTS = ("overwrite", "discard_changes", "discard_edits", "force")
#: Arguments that name what a call works on: "don't ask again" covers one target only.
TARGET_ARGUMENTS = ("layer", "path", "connection", "table", "layout", "name", "algorithm")
#: Internal steps that stand for a tool the user knows (blocking and approving follow it).
STANDS_FOR = {"processing.plan": "processing.run"}


def public_name(qualified_name: str) -> str:
    """The tool a call belongs to as the user knows it (``processing.plan`` is a run)."""
    return STANDS_FOR.get(qualified_name, qualified_name)


def overwrites(arguments: Mapping[str, Any] | None) -> list[str]:
    """The arguments of this call that allow replacing or discarding data."""
    return [k for k in OVERWRITE_ARGUMENTS if (arguments or {}).get(k) is True]


def changes_something(spec: Any, arguments: Mapping[str, Any] | None) -> bool:
    """True unless this call only reads: a read-only tool given ``path`` writes a file."""
    if not spec.read_only or public_name(spec.qualified_name) != spec.qualified_name:
        return True
    return (arguments or {}).get("path") is not None or bool(overwrites(arguments))


def is_destructive(spec: Any, arguments: Mapping[str, Any] | None) -> bool:
    """True if this call can delete or overwrite: by the tool's label or by its arguments."""
    return (bool(spec.destructive) and not spec.read_only) or bool(overwrites(arguments))


def reason(spec: Any, arguments: Mapping[str, Any] | None) -> str:
    """One clause saying why this call needs approval."""
    flags = overwrites(arguments)
    if flags:
        return f"{' and '.join(f'{f}=true' for f in flags)} lets it replace or discard data"
    return "it can change or delete data"


def scope(spec: Any, arguments: Mapping[str, Any] | None) -> str:
    """What one "don't ask again" covers: this tool, on this target, with these powers.

    Remembering the tool name alone let one tick approve every later ``processing_run`` or
    ``layers_remove`` (audit 2026-12-12).
    """
    args = arguments or {}
    body = {
        "tool": public_name(spec.qualified_name),
        "target": {k: args[k] for k in TARGET_ARGUMENTS if args.get(k) is not None},
        "overwrites": overwrites(args),
    }
    text = json.dumps(body, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


__all__ = [
    "OVERWRITE_ARGUMENTS",
    "STANDS_FOR",
    "TARGET_ARGUMENTS",
    "changes_something",
    "is_destructive",
    "overwrites",
    "public_name",
    "reason",
    "scope",
]
