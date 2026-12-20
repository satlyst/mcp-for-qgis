# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Enforce the import rules that keep the licence boundary and the plugin dependency-free.

Rules (ADR-0011, ADR-0012):

* mcp_for_qgis_protocol (MIT): standard library only. It is vendored into the QGIS plugin.
* mcp_for_qgis_host (GPL): standard library, QGIS (qgis, processing, osgeo), numpy (BSD; ships with
  every QGIS install and backs GDAL's array API), mcp_for_qgis_protocol and mcp_for_qgis_desktop
  (its own QGIS plugin shell, GPL, in qgis_plugin/). No third-party packages: it runs inside
  QGIS's own Python.
* mcp-for-qgis (proprietary): anything permissively licensed, but never QGIS, Qt or
  mcp_for_qgis_host. It must not even import them in tests: talking to QGIS happens over the
  host protocol only.

Exit code 1 lists every violation with file and line.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STDLIB = set(sys.stdlib_module_names)
QGIS_SIDE = {"qgis", "processing", "osgeo", "PyQt5", "PyQt6", "sip", "numpy"}

RULES: dict[str, tuple[set[str] | None, set[str]]] = {
    # package dir: (allowed top-level modules besides stdlib, or None = any; forbidden modules)
    "packages/mcp-for-qgis-protocol": ({"mcp_for_qgis_protocol"}, set()),
    "packages/mcp-for-qgis-host": (
        {"mcp_for_qgis_host", "mcp_for_qgis_protocol", "mcp_for_qgis_desktop", *QGIS_SIDE},
        set(),
    ),
    "packages/mcp-for-qgis": (None, {"mcp_for_qgis_host", "mcp_for_qgis_desktop", *QGIS_SIDE}),
}
TEST_ONLY = {"pytest", "mcp", "anyio"}  # allowed in tests of any package


def imports(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name.split(".")[0]) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module.split(".")[0]))
    return found


def main() -> int:
    violations: list[str] = []
    for pkg, (allowed, forbidden) in RULES.items():
        for path in sorted((ROOT / pkg).rglob("*.py")):
            is_test = "tests" in path.relative_to(ROOT / pkg).parts
            for line, mod in imports(path):
                rel = path.relative_to(ROOT)
                if mod in forbidden:
                    violations.append(f"{rel}:{line}: '{mod}' must never be imported here")
                elif allowed is not None and mod not in STDLIB and mod not in allowed:
                    if is_test and (mod in TEST_ONLY or mod == "mcp_for_qgis_protocol"):
                        continue
                    violations.append(
                        f"{rel}:{line}: '{mod}' is not allowed (stdlib + {sorted(allowed)})"
                    )
    if violations:
        print("Import boundary violations:")
        print("\n".join(f"  {v}" for v in violations))
        return 1
    print("Import boundaries OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
