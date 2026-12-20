# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The server's view of every available tool: lookup, MCP naming and keyword search."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp_for_qgis_protocol import ToolSpec

_WORD = re.compile(r"[a-z0-9]+")

# Small synonym table so agents find tools with everyday GIS words.
_SYNONYMS = {
    "load": ("add", "open"),
    "import": ("add", "open"),
    "open": ("add", "load"),
    "describe": ("info",),
    "inspect": ("info",),
    "metadata": ("info",),
    "projection": ("crs",),
    "reproject": ("crs", "transform"),
    "srs": ("crs",),
    "delete": ("remove",),
    "show": ("list", "info"),
    "algorithm": ("processing",),
    "analysis": ("processing",),
    "analyse": ("processing", "run"),
    "analyze": ("processing", "run"),
    "geoprocessing": ("processing",),
    "execute": ("run",),
    "toolbox": ("processing",),
}


def mcp_name(qualified: str) -> str:
    """MCP-safe tool name: ``layers.add`` → ``layers_add``.

    Many clients only accept ``[A-Za-z0-9_-]`` in tool names (the Anthropic API among them).
    """
    return qualified.replace(".", "_")


@dataclass(frozen=True)
class ToolsetEntry:
    """A toolset as the catalogue knows it."""

    name: str
    version: str
    description: str
    tools: tuple[ToolSpec, ...]


class Catalog:
    """All tools offered by the connected host(s)."""

    def __init__(self, toolsets: list[dict[str, Any]] | None = None) -> None:
        self._toolsets: dict[str, ToolsetEntry] = {}
        self._tools: dict[str, ToolSpec] = {}
        self._mcp_names: dict[str, str] = {}
        self._local: list[ToolsetEntry] = []
        self._patches: dict[str, Callable[[ToolSpec], ToolSpec]] = {}
        self._host_tools = 0
        if toolsets:
            self.load(toolsets)

    def load(self, toolsets: list[dict[str, Any]]) -> None:
        """Replace the host's tools with the wire-form toolsets from ``tools.list``.

        Server-side toolsets (:meth:`add_local`) and patches (:meth:`patch`) are kept.
        """
        self._toolsets.clear()
        self._tools.clear()
        self._mcp_names.clear()
        entries = [
            ToolsetEntry(
                ts["name"],
                ts.get("version", ""),
                ts.get("description", ""),
                tuple(ToolSpec.from_dict(t) for t in ts.get("tools", [])),
            )
            for ts in toolsets
        ]
        self._host_tools = sum(len(e.tools) for e in entries)
        for entry in [*entries, *self._local]:
            self._index(entry)

    def add_local(self, entry: ToolsetEntry) -> None:
        """Add a toolset implemented by the server itself (e.g. jobs)."""
        self._local.append(entry)
        if self._host_tools:
            self._index(entry)

    def patch(self, name: str, fn: Callable[[ToolSpec], ToolSpec]) -> None:
        """Adjust a host tool's spec whenever it is loaded (e.g. add a server-side argument)."""
        self._patches[name] = fn
        if name in self._tools:
            self._tools[name] = fn(self._tools[name])

    def _index(self, entry: ToolsetEntry) -> None:
        specs = tuple(
            self._patches[s.qualified_name](s) if s.qualified_name in self._patches else s
            for s in entry.tools
        )
        entry = ToolsetEntry(entry.name, entry.version, entry.description, specs)
        self._toolsets[entry.name] = entry
        for spec in specs:
            self._tools[spec.qualified_name] = spec
            self._mcp_names[mcp_name(spec.qualified_name)] = spec.qualified_name

    def fingerprint(self) -> str:
        """A digest of every tool's name, schemas and annotations: changes when the list does."""
        rows = [s.to_dict() for s in self.specs()]
        text = json.dumps(rows, sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).hexdigest()

    def __len__(self) -> int:
        """Number of host tools (0 means the host's tools are not loaded)."""
        return self._host_tools

    def toolsets(self) -> list[ToolsetEntry]:
        """Toolsets sorted by name."""
        return [self._toolsets[n] for n in sorted(self._toolsets)]

    def toolset(self, name: str) -> ToolsetEntry | None:
        """One toolset by name."""
        return self._toolsets.get(name)

    def specs(self) -> list[ToolSpec]:
        """Every tool, sorted by qualified name."""
        return [self._tools[n] for n in sorted(self._tools)]

    def get(self, name: str) -> ToolSpec | None:
        """Find a tool by qualified name, MCP name, or unambiguous short name."""
        if name in self._tools:
            return self._tools[name]
        if name in self._mcp_names:
            return self._tools[self._mcp_names[name]]
        short = [s for s in self._tools.values() if s.name == name]
        return short[0] if len(short) == 1 else None

    def suggest(self, name: str) -> list[str]:
        """Close matches for a misspelt tool name."""
        return difflib.get_close_matches(name, list(self._tools), n=5, cutoff=0.5)

    def search(self, query: str, limit: int = 10) -> list[ToolSpec]:
        """Rank tools by keyword match against names, descriptions and parameter names."""
        terms = _expand(_WORD.findall(query.lower()))
        if not terms:
            return self.specs()[:limit]
        scored: list[tuple[float, str, ToolSpec]] = []
        for spec in self._tools.values():
            score = _score(spec, terms)
            if score > 0:
                scored.append((-score, spec.qualified_name, spec))
        scored.sort()
        return [s for _, _, s in scored[:limit]]


def _expand(terms: list[str]) -> list[str]:
    out = list(terms)
    for t in terms:
        out.extend(_SYNONYMS.get(t, ()))
    return out


def _score(spec: ToolSpec, terms: list[str]) -> float:
    name_words = set(_WORD.findall(spec.qualified_name.lower()))
    summary_words = set(_WORD.findall(spec.summary.lower()))
    desc_words = set(_WORD.findall(spec.description.lower()))
    param_words = {w for p in spec.input_schema.get("properties", {}) for w in _WORD.findall(p)}
    score = 0.0
    for t in terms:
        if t in name_words:
            score += 5
        elif any(w.startswith(t) for w in name_words):
            score += 3
        if t in summary_words:
            score += 2
        elif t in desc_words:
            score += 1
        if t in param_words:
            score += 0.5
    return score
