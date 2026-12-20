# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Check that every Python source file starts with the SPDX licence of its package.

Usage: ``check_spdx.py [--fix]``. ``--fix`` inserts missing headers.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROPRIETARY = (
    "# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary\n"
    "# Copyright (c) 2026 Satlyst. All rights reserved.\n"
)
HEADERS = {
    "packages/mcp-for-qgis-protocol": (
        "# SPDX-License-Identifier: MIT\n# Copyright (c) 2026 Satlyst\n"
    ),
    "packages/mcp-for-qgis-host": (
        "# SPDX-License-Identifier: GPL-2.0-or-later\n# Copyright (c) 2026 Satlyst\n"
    ),
    "packages/mcp-for-qgis": PROPRIETARY,
    "scripts": PROPRIETARY,
}


def expected_header(path: Path) -> str | None:
    rel = path.relative_to(ROOT).as_posix()
    for prefix, header in HEADERS.items():
        if rel.startswith(prefix + "/"):
            return header
    return None


def main(argv: list[str]) -> int:
    fix = "--fix" in argv
    bad: list[str] = []
    for path in sorted(ROOT.glob("packages/**/*.py")) + sorted(ROOT.glob("scripts/**/*.py")):
        header = expected_header(path)
        if header is None:
            continue
        text = path.read_text(encoding="utf-8")
        spdx_line = header.splitlines()[0]
        lines = text.splitlines()
        first = (
            lines[1]
            if lines and lines[0].startswith("#!") and len(lines) > 1
            else (lines[0] if lines else "")
        )
        if first == spdx_line:
            continue
        if any(ln.startswith("# SPDX-License-Identifier:") for ln in lines[:3]):
            bad.append(f"{path.relative_to(ROOT)}: wrong licence (want '{spdx_line[2:]}')")
            continue
        if fix:
            path.write_text(header + text, encoding="utf-8")
        else:
            bad.append(f"{path.relative_to(ROOT)}: missing SPDX header")
    if bad:
        print("SPDX header problems (run scripts/ci/check_spdx.py --fix for missing ones):")
        print("\n".join(f"  {b}" for b in bad))
        return 1
    print("SPDX headers OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
