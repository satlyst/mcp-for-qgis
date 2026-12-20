# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Safety policy: permission modes, blocked tools, allowed paths, protected layers (ADR-0026).

Two policy files, both optional, TOML:

* the **user** policy, ``$XDG_CONFIG_HOME/mcp-for-qgis/policy.toml``
  (``~/.config/mcp-for-qgis/...``);
* the **project** policy, ``mcp-for-qgis.toml`` in the folder the server starts in, or the file
  given with ``mcp-for-qgis serve --policy``.

::

    [permissions]
    mode = "ask"  # read-only | ask | allow
    python = false  # python.execute (user policy or --allow-python only)
    network = true  # tools that reach the internet

    [paths]
    allowed = ["~/gis", "./outputs"]  # files may be written only here (and the temp folder)

    [tools]
    blocked = ["db.execute", "layers.remove"]  # names or patterns (fnmatch)

    [layers]
    protected = ["parcels", "/data/authoritative/*"]  # names, ids or source paths

A project policy can only make things stricter than the user's: the stricter mode wins,
blocked tools and protected layers add up, allowed paths narrow, and it cannot turn on
``python`` or the network. Command-line flags (``--permission``, ``--allow-python``) speak for
the user. Without any policy the mode is ``allow`` and nothing is restricted.

The server enforces the mode, blocked tools and the network switch before a call reaches QGIS;
the host enforces paths and protected layers (it sees every file written and every layer
changed), from ``MCP_FOR_QGIS_HOST_POLICY``.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[import-not-found, unused-ignore]

log = logging.getLogger(__name__)

Mode = Literal["read-only", "ask", "allow"]
MODES: tuple[Mode, ...] = ("read-only", "ask", "allow")
_STRICTNESS = {"read-only": 2, "ask": 1, "allow": 0}
PROJECT_FILE = "mcp-for-qgis.toml"
HOST_ENV = "MCP_FOR_QGIS_HOST_POLICY"


class PolicyError(ValueError):
    """A policy file that cannot be used (the server refuses to start rather than guess)."""


@dataclass(frozen=True)
class Policy:
    """The effective policy.

    Args:
        mode: read-only (no tool that changes anything), ask (the user approves each tool
            that can delete or overwrite), or allow.
        python: python.execute exists.
        network: Tools that reach outside the machine may run.
        allowed_paths: Folders files may be written under; None means anywhere.
        blocked_tools: Tool names or fnmatch patterns that are refused.
        protected_layers: Layer names, ids or source paths (patterns) that may not change.
        sources: The files this policy was read from.
    """

    mode: Mode = "allow"
    python: bool = False
    network: bool = True
    allowed_paths: tuple[str, ...] | None = None
    blocked_tools: tuple[str, ...] = ()
    protected_layers: tuple[str, ...] = ()
    sources: tuple[str, ...] = field(default=())
    #: Keys a file actually set ("python", "network"), so an absent key changes nothing.
    explicit: frozenset[str] = field(default=frozenset(), compare=False)

    def blocked(self, qualified_name: str) -> str | None:
        """The pattern that blocks a tool, if any (matches ``a.b`` and ``a_b`` spellings)."""
        name = qualified_name.replace(".", "_")
        for pattern in self.blocked_tools:
            if fnmatch.fnmatchcase(name, pattern.replace(".", "_")):
                return pattern
        return None

    def host_env(self) -> dict[str, str]:
        """The environment that tells the QGIS host (and workers) its share."""
        return {HOST_ENV: json.dumps({
            "protected_layers": list(self.protected_layers),
            "write_roots": None if self.allowed_paths is None else list(self.allowed_paths),
            "python": self.python,
            "network": self.network,
        })}  # fmt: skip

    def summary(self) -> dict[str, Any]:
        """For safety.status."""
        return {
            "mode": self.mode,
            "python": self.python,
            "network": self.network,
            "allowed_paths": list(self.allowed_paths) if self.allowed_paths is not None else None,
            "blocked_tools": list(self.blocked_tools),
            "protected_layers": list(self.protected_layers),
            "policy_files": list(self.sources),
        }


def user_policy_path() -> Path:
    """Where the user policy lives."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / "mcp-for-qgis" / "policy.toml"


def load(
    *,
    project_file: str | None = None,
    project_dir: str | None = None,
    mode: Mode | None = None,
    allow_python: bool = False,
    user_file: str | None = None,
) -> Policy:
    """The effective policy from the user file, the project file and command-line flags.

    Raises:
        PolicyError: A policy file exists but is invalid (named file missing, bad TOML,
            unknown keys or values).
    """
    user_path = Path(user_file) if user_file else user_policy_path()
    user = _read(user_path) if user_path.is_file() else Policy()
    if mode is not None:
        user = replace(user, mode=mode)
    if allow_python:
        user = replace(user, python=True)
    if project_file:
        path = Path(project_file).expanduser()
        if not path.is_file():
            raise PolicyError(f"Policy file {path} does not exist.")
    else:
        path = Path(project_dir or os.getcwd()) / PROJECT_FILE
    if not path.is_file():
        return user
    return merge(user, _read(path))


def merge(user: Policy, project: Policy) -> Policy:
    """Combine: the project policy may only tighten the user's."""
    stricter = max(user.mode, project.mode, key=lambda m: _STRICTNESS[m])
    if project.python and not user.python:
        log.warning("the project policy asks for python = true; only the user can enable it")
    return Policy(
        mode=stricter,
        python=user.python and (project.python or "python" not in project.explicit),
        network=user.network and (project.network or "network" not in project.explicit),
        allowed_paths=_narrow(user.allowed_paths, project.allowed_paths),
        blocked_tools=tuple(dict.fromkeys(user.blocked_tools + project.blocked_tools)),
        protected_layers=tuple(dict.fromkeys(user.protected_layers + project.protected_layers)),
        sources=user.sources + project.sources,
    )


def _narrow(a: tuple[str, ...] | None, b: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """Folders inside both lists (None = anywhere)."""
    if a is None:
        return b
    if b is None:
        return a
    out = []
    for x in a:
        for y in b:
            if _inside(y, x):
                out.append(y)
            elif _inside(x, y):
                out.append(x)
    return tuple(dict.fromkeys(out))


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


_KEYS = {
    "permissions": {"mode", "python", "network"},
    "paths": {"allowed"},
    "tools": {"blocked"},
    "layers": {"protected"},
}


def _read(path: Path) -> Policy:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyError(f"Cannot read policy file {path}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        hint = ""
        if "\\" in text:  # the usual cause on Windows: "C:\gis\out" in double quotes
            hint = (
                " In TOML a backslash inside double quotes starts an escape: write Windows "
                "paths in single quotes ('C:\\gis\\out') or with forward slashes (\"C:/gis/out\")."
            )
        raise PolicyError(f"Cannot read policy file {path}: {exc}.{hint}") from exc
    for table, keys in data.items():
        if table not in _KEYS:
            raise PolicyError(f"{path}: unknown section [{table}]; known: "
                              f"{', '.join(_KEYS)}.")  # fmt: skip
        if not isinstance(keys, dict):
            raise PolicyError(f"{path}: [{table}] must be a table.")
        unknown = set(keys) - _KEYS[table]
        if unknown:
            raise PolicyError(f"{path}: unknown key(s) {sorted(unknown)} in [{table}].")
    perms = data.get("permissions", {})
    mode = perms.get("mode", "allow")
    if mode not in MODES:
        raise PolicyError(f"{path}: mode must be one of {', '.join(MODES)}, not {mode!r}.")
    for key in ("python", "network"):
        if key in perms and not isinstance(perms[key], bool):
            raise PolicyError(f"{path}: {key} must be true or false.")
    allowed = data.get("paths", {}).get("allowed")
    roots = None
    if allowed is not None:
        roots = tuple(_absolute(p, path.parent, path) for p in _strings(allowed, path, "allowed"))
    return Policy(
        mode=mode,
        python=bool(perms.get("python", False)),
        network=bool(perms.get("network", True)),
        allowed_paths=roots,
        blocked_tools=tuple(_strings(data.get("tools", {}).get("blocked", []), path, "blocked")),
        protected_layers=tuple(
            _strings(data.get("layers", {}).get("protected", []), path, "protected")
        ),
        sources=(str(path),),
        explicit=frozenset(k for k in ("python", "network") if k in perms),
    )


def _strings(value: Any, path: Path, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PolicyError(f"{path}: {key} must be a list of strings.")
    return list(value)


def _absolute(value: str, base: Path, path: Path) -> str:
    p = Path(os.path.expandvars(value)).expanduser()
    if not p.is_absolute():
        p = base / p
    resolved = os.path.realpath(p)
    if not os.path.isdir(resolved):
        log.warning("%s: allowed folder %s does not exist (yet)", path, resolved)
    return resolved


#: Alias that reads well at call sites outside this module.
load_policy = load

__all__ = ["HOST_ENV", "MODES", "Mode", "Policy", "PolicyError", "load", "load_policy", "merge"]
