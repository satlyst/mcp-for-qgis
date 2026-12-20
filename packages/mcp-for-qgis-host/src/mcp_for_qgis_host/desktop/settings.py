# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The plugin's settings, stored in the QGIS profile (``QgsSettings``, under ``mcp-for-qgis/``)."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, fields
from typing import Any

from mcp_for_qgis_host.policy import HostPolicy

PREFIX = "mcp-for-qgis/"
#: How the list settings are stored: 2 = one entry per line. Version 1 (no version stored)
#: also split on commas, which cut "Roads, major" and "/data/Smith, John" in two.
LISTS_VERSION = 2
_LISTS = ("protected_layers", "allowed_folders", "blocked_tools")


@dataclass
class Settings:
    """What the user chose in the MCP for QGIS panel.

    Args:
        auto_start: Start the server when QGIS starts.
        port: Port on 127.0.0.1 (0 = any free port; the connection file says which).
        instance_name: Name for ``mcp-for-qgis serve --desktop --instance``
            (default ``qgis-<pid>``).
        confirm_destructive: Ask in QGIS before any tool that can delete or overwrite data,
            whatever the server's permission mode.
        protected_layers: Layer name, id or file patterns the AI may not change (one per line).
        allowed_folders: Folders the AI may write files under (one per line; empty = anywhere).
        blocked_tools: Tool name patterns the AI may not use (one per line, e.g. ``python_*``).
        allow_python: Offer python_execute (the server must allow it too).
        allow_network: Allow tools that reach the internet.
        lists_version: Format of the three lists as stored (see LISTS_VERSION).
    """

    auto_start: bool = False
    port: int = 0
    instance_name: str = ""
    confirm_destructive: bool = True
    protected_layers: str = ""
    allowed_folders: str = ""
    blocked_tools: str = ""
    allow_python: bool = False
    allow_network: bool = True
    lists_version: int = LISTS_VERSION

    @classmethod
    def load(cls) -> Settings:
        """Read from the QGIS profile."""
        from qgis.core import QgsSettings

        store = QgsSettings()
        out = cls()
        for f in fields(cls):
            default = getattr(out, f.name)
            value = store.value(PREFIX + f.name, default)
            setattr(out, f.name, _coerce(value, default))
        if not store.contains(PREFIX + "lists_version"):
            # Saved by an older plugin, which split the lists on commas too: keep that meaning.
            for name in _LISTS:
                setattr(out, name, getattr(out, name).replace(",", "\n"))
        out.lists_version = LISTS_VERSION
        return out

    def save(self) -> None:
        """Write to the QGIS profile."""
        from qgis.core import QgsSettings

        store = QgsSettings()
        for f in fields(self):
            store.setValue(PREFIX + f.name, getattr(self, f.name))

    def policy(self) -> HostPolicy:
        """The safety rules these settings set (merged with the server's on each call)."""
        folders = _lines(self.allowed_folders)
        return HostPolicy(
            protected_layers=tuple(_lines(self.protected_layers)),
            write_roots=tuple(folders) if folders else None,
            python=self.allow_python,
            network=self.allow_network,
        )

    def blocked(self, tool: str) -> str | None:
        """The pattern that blocks ``tool`` (either spelling: ``a.b`` or ``a_b``), if any."""
        names = {tool, tool.replace(".", "_")}
        for pattern in _lines(self.blocked_tools):
            spellings = {pattern, pattern.replace(".", "_")}
            if any(fnmatch.fnmatchcase(n, p) for n in names for p in spellings):
                return pattern
        return None


def _lines(text: str) -> list[str]:
    """One entry per line: a comma may be part of a layer name or a folder path."""
    return [part.strip() for part in text.splitlines() if part.strip()]


def _coerce(value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return bool(value)
    if isinstance(default, int):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return "" if value is None else str(value)


__all__ = ["Settings"]
