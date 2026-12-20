# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from mcp_for_qgis.hosts import HostClient, HostError, RpcHost
from mcp_for_qgis_protocol import framing
from mcp_for_qgis_protocol.errors import ErrorCode

from .conftest import fake_host

pytestmark = pytest.mark.anyio


async def test_handshake_and_list(host: HostClient) -> None:
    info = await host.start()
    assert info["name"] == "fake-host"
    assert host.alive
    assert await host.start() is info or (await host.start()) == info  # idempotent
    toolsets = await host.list_toolsets()
    assert [ts["name"] for ts in toolsets] == ["demo", "layers", "processing", "project"]


async def test_call_and_progress(host: HostClient) -> None:
    await host.start()
    seen: list[tuple[float, float | None, str | None]] = []
    result = await host.call_tool(
        "demo.sleep", {"seconds": 0.01}, progress=lambda p, t, m: seen.append((p, t, m))
    )
    assert result["data"] == {"slept": 0.01}
    assert seen == [(0.0, 0.01, "sleeping")]


async def test_concurrent_requests_are_matched(host: HostClient) -> None:
    await host.start()
    results = await asyncio.gather(
        host.call_tool("demo.sleep", {"seconds": 0.05}),
        host.call_tool("demo.info", {}),
        host.call_tool("layers.add", {"source": "/x.tif"}),
    )
    assert results[0]["data"] == {"slept": 0.05}
    assert results[1]["data"] == {"layer_count": 0}
    assert results[2]["data"] == {"added": "/x.tif"}


async def test_crash_fails_pending_and_restart(host: HostClient) -> None:
    await host.start()
    with pytest.raises(HostError, match="exited"):
        await host.call_tool("demo.crash", {})
    await asyncio.sleep(0.05)
    assert not host.alive
    with pytest.raises(HostError, match="not running"):
        await host.request("host.ping")
    assert await host.ensure_started() is True
    assert host.restarts == 1
    assert await host.ensure_started() is False
    assert (await host.call_tool("demo.info", {}))["data"] == {"layer_count": 0}


async def test_timeout() -> None:
    client = fake_host()
    try:
        await client.start()
        with pytest.raises(HostError) as err:
            await client.call_tool("demo.sleep", {"seconds": 2}, timeout=0.2)
        assert err.value.code == ErrorCode.TIMEOUT
    finally:
        await client.stop()


async def test_start_failure_keeps_stderr() -> None:
    client = fake_host(FAKE_HOST_FAIL_START="1")
    with pytest.raises(HostError) as err:
        await client.start()
    assert "cannot import qgis.core" in err.value.stderr
    assert not client.alive
    await client.stop()


async def test_missing_executable() -> None:
    client = HostClient(["/nonexistent/python", "-m", "x"])
    with pytest.raises(HostError, match="Could not start"):
        await client.start()


async def test_protocol_error_response(host: HostClient) -> None:
    await host.start()
    with pytest.raises(HostError) as err:
        await host.request("no.such.method")
    assert err.value.code == ErrorCode.METHOD_NOT_FOUND


async def test_stderr_is_captured(host: HostClient) -> None:
    await host.start()
    await host.call_tool("demo.noisy", {})
    await asyncio.sleep(0.05)
    assert "some library chatter" in host.stderr_tail()


async def test_stop_is_idempotent(host: HostClient) -> None:
    await host.stop()
    await host.start()
    await host.stop()
    await host.stop()
    assert not host.alive


class _Recording(RpcHost):
    """A host that never answers; records what is written to it."""

    def __init__(self, *, cancel: bool) -> None:
        super().__init__(start_timeout=1, call_timeout=5)
        self.host_info = {"name": "qgis", "cancel": cancel}
        self.sent: list[dict[str, Any]] = []

    @property
    def alive(self) -> bool:
        return True

    async def _write(self, data: bytes) -> None:
        self.sent.append(framing.decode(data))


async def test_a_call_given_up_is_cancelled_on_a_host_that_listens() -> None:
    """QGIS Desktop reads messages while a call waits: when the client cancels the request,
    or the wait for the answer times out, the work in QGIS is told to stop."""
    host = _Recording(cancel=True)
    with pytest.raises(HostError) as err:
        await host.call_tool("processing.run", {}, timeout=0.05)
    assert err.value.code == ErrorCode.TIMEOUT
    await asyncio.sleep(0)
    call, cancel = host.sent
    assert cancel["method"] == "tools.cancel" and "id" not in cancel
    assert cancel["params"] == {"call_id": call["params"]["call_id"]}

    task = asyncio.ensure_future(host.call_tool("processing.run", {}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert [m["method"] for m in host.sent[2:]] == ["tools.call", "tools.cancel"]
    assert host.sent[3]["params"] == {"call_id": host.sent[2]["params"]["call_id"]}


async def test_a_host_that_cannot_listen_is_not_sent_a_cancel() -> None:
    host = _Recording(cancel=False)  # a headless host reads its next message after the call
    with pytest.raises(HostError):
        await host.call_tool("processing.run", {}, timeout=0.05)
    await asyncio.sleep(0)
    assert [m["method"] for m in host.sent] == ["tools.call"]
