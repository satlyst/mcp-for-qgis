# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The host's share of the safety policy (ADR-0026).

The server loads the policy files, decides permission modes and asks the user; it passes the
host what only the host can enforce, as JSON in ``OROGEN_HOST_POLICY``:

* ``protected_layers``: name, id or source-path patterns (``fnmatch``). Protected vector
  layers are made read-only; a call that changes a protected layer's data, fields or CRS, or
  removes it, is rolled back and fails (see :mod:`orogen_qgis.journal`); nothing may be
  written over its source file. Display settings (style, name, visibility) may change.
* ``write_roots``: folders files may be written under (plus the system temp folder), or
  ``null`` for anywhere.
* ``python``: whether ``python.execute`` exists at all.
* ``network``: False refuses network connections from ``python.execute`` code (the server
  refuses open-world tools itself).
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orogen_protocol import ToolError

log = logging.getLogger(__name__)

ENV = "OROGEN_HOST_POLICY"


@dataclass(frozen=True)
class HostPolicy:
    """What the host enforces."""

    protected_layers: tuple[str, ...] = ()
    write_roots: tuple[str, ...] | None = None
    python: bool = False
    network: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> HostPolicy:
        """Read ``OROGEN_HOST_POLICY``; a malformed value fails closed (nothing writable)."""
        raw = (environ if environ is not None else os.environ).get(ENV, "").strip()
        if not raw:
            return cls()
        try:
            return cls.from_dict(json.loads(raw))
        except (ValueError, TypeError, AttributeError) as exc:
            log.error("ignoring malformed %s (%s): refusing all writes", ENV, exc)
            return cls(write_roots=(), python=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HostPolicy:
        """Build from the JSON form (``OROGEN_HOST_POLICY``, or the desktop handshake).

        Raises:
            TypeError, ValueError, AttributeError: If ``data`` is malformed.
        """
        roots = data.get("write_roots")
        return cls(
            protected_layers=tuple(str(p) for p in data.get("protected_layers") or ()),
            write_roots=None if roots is None else tuple(str(r) for r in roots),
            python=bool(data.get("python", False)),
            network=bool(data.get("network", True)),
        )

    def merge(self, other: HostPolicy) -> HostPolicy:
        """The stricter combination: both must allow (QGIS Desktop: plugin settings + server).

        Protected layers are combined, write folders must satisfy both (a folder allowed by
        one side only is dropped), and Python and the network need both sides.
        """
        if self.write_roots is None:
            roots = other.write_roots
        elif other.write_roots is None:
            roots = self.write_roots
        else:
            mine = [os.path.realpath(os.path.expanduser(r)) for r in self.write_roots]
            theirs = [os.path.realpath(os.path.expanduser(r)) for r in other.write_roots]
            kept = {a for a in mine if any(_inside(a, b) for b in theirs)}
            kept |= {b for b in theirs if any(_inside(b, a) for a in mine)}
            roots = tuple(sorted(kept))
        layers = tuple(dict.fromkeys((*self.protected_layers, *other.protected_layers)))
        return HostPolicy(protected_layers=layers, write_roots=roots,
                          python=self.python and other.python,
                          network=self.network and other.network)  # fmt: skip

    # ------------------------------------------------------------------ layers

    def is_protected(self, layer: Any) -> bool:
        """True if ``layer`` (a QgsMapLayer) matches a protected pattern."""
        if not self.protected_layers:
            return False
        names = {layer.name(), layer.id(), *_source_paths(layer)}
        return any(
            fnmatch.fnmatchcase(name, pattern)
            for pattern in self.protected_layers
            for name in names
        )

    def protected_sources(self, project: Any) -> set[str]:
        """Real paths of every protected layer's source files."""
        out: set[str] = set()
        for layer in project.mapLayers().values():
            if self.is_protected(layer):
                out.update(os.path.realpath(p) for p in _source_paths(layer))
        return out

    # ------------------------------------------------------------------ files

    def check_write(self, path: Path) -> None:
        """Refuse a write outside the allowed folders or over a protected layer's source.

        Raises:
            ToolError: ``path_not_allowed`` or ``protected_layer``.
        """
        real = os.path.realpath(path)
        if self.write_roots is not None:
            roots = [os.path.realpath(os.path.expanduser(r)) for r in self.write_roots]
            roots.append(os.path.realpath(tempfile.gettempdir()))
            if not any(_inside(real, root) for root in roots):
                raise ToolError(
                    f"Writing '{path}' is not allowed by the policy: files may be written only "
                    f"under {', '.join(roots[:-1]) or '(no folders)'} or the temp folder.",
                    code="path_not_allowed",
                    hint="Write under an allowed folder, or ask the user to add this folder to "
                    "[paths] allowed in their Orogen policy file.",
                )
        if self.protected_layers:
            from qgis.core import QgsProject

            if real in self.protected_sources(QgsProject.instance()):
                raise ToolError(
                    f"'{path}' is the source of a protected layer; it cannot be written.",
                    code="protected_layer",
                    hint="Write to a new file. Protected layers are set in the Orogen policy.",
                )


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives on Windows
        return False


def _source_paths(layer: Any) -> list[str]:
    """File paths a layer reads (empty for databases and services)."""
    try:
        from qgis.core import QgsProviderRegistry

        parts = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
        path = parts.get("path") or ""
    except Exception:  # pragma: no cover - provider without decodeUri
        path = layer.source().split("|", 1)[0]
    return [path] if path and os.path.isabs(path) else []


_current = HostPolicy.from_env()


def current() -> HostPolicy:
    """The policy this host runs under."""
    return _current


def set_current(policy: HostPolicy) -> None:
    """Replace the policy (tests)."""
    global _current  # noqa: PLW0603 - one policy per host process
    _current = policy


__all__ = ["ENV", "HostPolicy", "current", "set_current"]
