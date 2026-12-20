# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Allow ``python -m mcp_for_qgis``."""

import sys

from mcp_for_qgis.cli import main

sys.exit(main())
