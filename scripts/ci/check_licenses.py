# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Fail if the ``mcp-for-qgis`` server depends (transitively) on copyleft packages.

The server is GPL-2.0-or-later (ADR-0031). Its dependencies stay permissive, which keeps
everything compatible with GPL version 2.

Walks the installed dependency closure of the ``mcp-for-qgis`` distribution and classifies each
package's licence from its metadata (License-Expression, License, classifiers). Copyleft
(GPL, AGPL, LGPL, SSPL, EUPL) and unknown licences fail the check unless explicitly reviewed
in ``REVIEWED`` below.
"""

from __future__ import annotations

import re
import sys
from importlib import metadata

ROOT_DIST = "mcp-for-qgis"
INTERNAL = {"mcp-for-qgis", "mcp-for-qgis-protocol"}

PERMISSIVE = re.compile(
    r"\b(MIT|BSD|Apache|ISC|PSF|Python Software Foundation|MPL|Mozilla|Unlicense|0BSD|Zlib"
    r"|CC0|HPND|Public Domain)\b",
    re.IGNORECASE,
)
COPYLEFT = re.compile(r"\b(A?GPL|LGPL|SSPL|EUPL|General Public License)\b", re.IGNORECASE)

# Packages whose metadata is unclear but whose licence was checked by hand: name -> licence.
REVIEWED: dict[str, str] = {}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def licence_of(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    parts = [meta.get("License-Expression") or ""]
    lic = meta.get("License") or ""
    if len(lic) < 200:  # some packages paste the full licence text here
        parts.append(lic)
    parts += [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if "License" in c]
    return " | ".join(p for p in parts if p).strip() or "UNKNOWN"


def closure(root: str) -> dict[str, metadata.Distribution]:
    seen: dict[str, metadata.Distribution] = {}
    stack = [root]
    while stack:
        name = norm(stack.pop())
        if name in seen:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue  # optional / platform-specific dependency not installed here
        seen[name] = dist
        for req in dist.requires or []:
            if "extra ==" in req:
                continue
            marker_ok = True
            if ";" in req:
                from packaging.markers import Marker  # packaging ships with pip/setuptools

                marker_ok = Marker(req.split(";", 1)[1]).evaluate()
            if marker_ok:
                stack.append(re.split(r"[\s<>=!~\[;(]", req, maxsplit=1)[0])
    return seen


def main() -> int:
    failures = []
    rows = []
    for name, dist in sorted(closure(ROOT_DIST).items()):
        if name in INTERNAL:
            continue
        lic = REVIEWED.get(name) or licence_of(dist)
        if COPYLEFT.search(lic) and not re.search(r"\bLGPL.*exception|GPL-compatible", lic):
            status = "COPYLEFT"
        elif PERMISSIVE.search(lic) or name in REVIEWED:
            status = "ok"
        else:
            status = "UNKNOWN"
        rows.append(f"  {status:8} {name}=={dist.version}: {lic}")
        if status != "ok":
            failures.append(name)
    print(f"Dependency licences of '{ROOT_DIST}':")
    print("\n".join(rows))
    if failures:
        print(f"\nFAIL: {len(failures)} package(s) need review: {', '.join(failures)}")
        print("Remove them, or check the licence by hand and add them to REVIEWED.")
        return 1
    print("\nLicence check OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
