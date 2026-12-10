# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Allow ``python -m orogen``."""

import sys

from orogen.cli import main

sys.exit(main())
