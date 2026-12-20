# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Skills: workflow guides an agent reads before a GIS job (design §5.8).

A skill is a folder holding ``SKILL.md``: front matter between ``---`` lines, then Markdown::

    ---
    name: watershed-delineation
    description: Delineate catchments and streams from a DEM and outlet points.
    toolsets: [processing, layers, map]
    version: 1
    ---
    # Watershed delineation
    ...

Skills ship with the server (``mcp_for_qgis/skills``); users add folders with ``--skills-dir`` or
``MCP_FOR_QGIS_SKILLS_PATH`` (``os.pathsep``-separated). A user skill replaces a bundled one with
the same name. They reach the agent as the ``list_skills`` / ``get_skill`` meta-tools, as MCP
prompts and as ``skill://<name>`` resources.

The front matter is a deliberately small subset of YAML (``key: value`` and ``[a, b]`` lists),
so no YAML library is needed and a malformed file fails loudly instead of half-parsing.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

BUNDLED = Path(__file__).parent / "skills"
ENV_PATH = "MCP_FOR_QGIS_SKILLS_PATH"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")


class SkillError(ValueError):
    """A SKILL.md that cannot be used."""


@dataclass(frozen=True)
class Skill:
    """One workflow guide."""

    name: str
    description: str
    body: str
    path: Path
    toolsets: tuple[str, ...] = ()
    version: str = ""
    extra: dict[str, str | list[str]] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        """The skill's MCP resource URI."""
        return f"skill://{self.name}"

    def summary(self) -> dict[str, object]:
        """The listing row."""
        return {
            "name": self.name,
            "description": self.description,
            "toolsets": list(self.toolsets),
            "version": self.version,
            "uri": self.uri,
        }


def parse(text: str, path: Path) -> Skill:
    """Parse a SKILL.md.

    Raises:
        SkillError: Missing or malformed front matter, or a missing name/description.
    """
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"{path}: SKILL.md must start with a '---' front-matter line")
    try:
        end = next(i for i, ln in enumerate(lines[1:], 1) if ln.strip() == "---")
    except StopIteration:
        raise SkillError(f"{path}: front matter is not closed with '---'") from None
    meta: dict[str, str | list[str]] = {}
    for number, line in enumerate(lines[1:end], 2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _KEY_RE.match(line)
        if match is None:
            raise SkillError(f"{path}:{number}: expected 'key: value', got {line.strip()!r}")
        meta[match.group(1)] = _value(match.group(2).strip())
    name = meta.pop("name", "")
    description = meta.pop("description", "")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise SkillError(
            f"{path}: 'name' must be lower-case letters, digits and '-' (got {name!r})"
        )
    if not isinstance(description, str) or not description:
        raise SkillError(f"{path}: 'description' is required")
    toolsets = meta.pop("toolsets", [])
    version = meta.pop("version", "")
    body = "\n".join(lines[end + 1 :]).strip() + "\n"
    return Skill(
        name=name,
        description=description,
        body=body,
        path=path,
        toolsets=tuple(toolsets) if isinstance(toolsets, list) else (toolsets,),
        version=version if isinstance(version, str) else ", ".join(version),
        extra=meta,
    )


def _value(raw: str) -> str | list[str]:
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        return [_unquote(v.strip()) for v in inner.split(",") if v.strip()] if inner else []
    return _unquote(raw)


def _unquote(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return raw


def search_path(extra: Iterable[str | os.PathLike[str]] = ()) -> list[Path]:
    """Skill folders, lowest priority first: bundled, ``MCP_FOR_QGIS_SKILLS_PATH``, then extra."""
    env = [p for p in os.environ.get(ENV_PATH, "").split(os.pathsep) if p]
    return [BUNDLED, *(Path(p).expanduser() for p in env), *(Path(p).expanduser() for p in extra)]


def load(folders: Iterable[Path]) -> dict[str, Skill]:
    """Load every ``*/SKILL.md`` under ``folders``; later folders override earlier ones.

    Bad skills are logged and skipped, so one broken user file does not hide the rest.
    """
    skills: dict[str, Skill] = {}
    for folder in folders:
        if not folder.is_dir():
            if folder != BUNDLED:
                log.warning("skills folder %s does not exist", folder)
            continue
        for path in sorted(folder.glob("*/SKILL.md")):
            try:
                skill = parse(path.read_text(encoding="utf-8"), path)
            except (OSError, UnicodeDecodeError, SkillError) as exc:
                log.warning("skipping skill %s: %s", path, exc)
                continue
            if skill.name in skills:
                log.info("skill %s from %s replaces %s", skill.name, path, skills[skill.name].path)
            skills[skill.name] = skill
    return dict(sorted(skills.items()))


__all__ = ["BUNDLED", "ENV_PATH", "Skill", "SkillError", "load", "parse", "search_path"]
