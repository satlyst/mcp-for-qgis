# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Repository-wide test setup.

Every test, and every QGIS host a test starts, uses a throw-away QGIS profile: without this,
tests that save database connections or auth configurations would write them into the
developer's QGIS Desktop profile (the host's default, like ``qgis_process``).
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

_PROFILE = tempfile.mkdtemp(prefix="mcp-for-qgis-test-qgis-profile-")
os.environ["MCP_FOR_QGIS_QGIS_PROFILE"] = _PROFILE
os.environ.pop("QGIS_CUSTOM_CONFIG_PATH", None)
atexit.register(shutil.rmtree, _PROFILE, True)
