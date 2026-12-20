#!/usr/bin/env bash
# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
#
# Development setup: a venv on QGIS's own Python (so PyQGIS is importable) with the workspace
# installed in editable mode. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/../.."

QGIS_PYTHON="${QGIS_PYTHON:-/usr/bin/python3}"
export PYTHONNOUSERSITE=1   # a pip-installed PyQt5 in ~/.local breaks `import qgis.core`

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi
if ! "$QGIS_PYTHON" -c "import qgis.core" 2>/dev/null; then
  echo "warning: $QGIS_PYTHON cannot import qgis.core; QGIS tests will be skipped." >&2
  echo "         Install QGIS 3.40+ (scripts/dev/install-qgis-ubuntu.sh) or set QGIS_PYTHON." >&2
fi

if [ ! -x .venv/bin/python ]; then
  uv venv --python "$QGIS_PYTHON" --system-site-packages .venv
fi
uv sync
echo
echo "Done. Add 'export PYTHONNOUSERSITE=1' to your shell profile, then try: uv run mcp-for-qgis doctor"
