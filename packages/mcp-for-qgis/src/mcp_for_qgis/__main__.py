# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Allow ``python -m mcp_for_qgis``."""

import sys

from mcp_for_qgis.cli import main

sys.exit(main())
