# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.hosts import HostClient

FAKE_HOST = str(Path(__file__).with_name("fake_host.py"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def fake_host(**env: str) -> HostClient:
    return HostClient([sys.executable, FAKE_HOST], env=env, start_timeout=20, call_timeout=20)


@pytest.fixture
async def host() -> AsyncIterator[HostClient]:
    client = fake_host()
    yield client
    await client.stop()


@pytest.fixture
async def app() -> AsyncIterator[McpForQgisApp]:
    application = McpForQgisApp(fake_host())
    await application.start()
    yield application
    await application.close()
