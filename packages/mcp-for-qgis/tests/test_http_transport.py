# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Streamable HTTP: loopback bind, bearer token, Host/Origin checks, sessions, GET stream."""

from __future__ import annotations

import contextlib
import json
import os
import socket
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from mcp_for_qgis import http_transport as ht
from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.mcp_server import build_server

from .conftest import fake_host

pytestmark = pytest.mark.anyio
TOKEN = "t" * 43
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@contextlib.asynccontextmanager
async def http_server(app: McpForQgisApp, **options: Any) -> AsyncIterator[ht.Listener]:
    listener = ht.bind("127.0.0.1", 0)
    server = build_server(app, mode="eager", skills={})
    asgi = ht.build_asgi(server, port=listener.port, token=TOKEN, **options)
    runner = uvicorn.Server(uvicorn.Config(asgi, log_level="warning", lifespan="on"))
    async with anyio.create_task_group() as tg:
        tg.start_soon(lambda: runner.serve(sockets=[listener.sock]))
        with anyio.fail_after(10):
            while not runner.started:
                await anyio.sleep(0.02)
        try:
            yield listener
        finally:
            runner.should_exit = True


def authed(**extra: str) -> dict[str, str]:
    return {**ACCEPT, "authorization": f"Bearer {TOKEN}", **extra}


async def test_token_host_and_origin_are_enforced(app: McpForQgisApp) -> None:
    async with http_server(app) as listener, httpx2.AsyncClient() as raw:
        url = listener.url
        missing = await raw.post(url, json=INIT, headers=ACCEPT)
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == 'Bearer realm="mcp-for-qgis"'
        assert "missing bearer token" in missing.json()["error"]["message"]
        wrong = await raw.post(url, json=INIT, headers={**ACCEPT, "authorization": "Bearer x"})
        assert wrong.status_code == 401 and "wrong" in wrong.json()["error"]["message"]

        evil_origin = await raw.post(url, json=INIT, headers=authed(origin="http://evil.test"))
        assert evil_origin.status_code == 403
        rebound = await raw.post(url, json=INIT, headers=authed(host=f"evil.test:{listener.port}"))
        assert rebound.status_code == 421
        other_port = await raw.post(url, json=INIT, headers=authed(host="127.0.0.1:1"))
        assert other_port.status_code == 421

        local = await raw.post(url, json=INIT, headers=authed(origin="http://localhost:6274"))
        assert local.status_code == 200 and local.headers.get("mcp-session-id")


async def test_session_with_get_stream_gets_list_changed() -> None:
    application = McpForQgisApp(fake_host(FAKE_HOST_FAIL_START="1"))
    await application.start()
    seen: list[str] = []

    async def on_message(message: Any) -> None:
        method = getattr(getattr(message, "root", message), "method", None)
        if method:
            seen.append(method)

    try:
        async with http_server(application) as listener:
            http = create_mcp_http_client(headers={"Authorization": f"Bearer {TOKEN}"})
            transport = streamable_http_client(listener.url, http_client=http)
            async with Client(transport, mode="legacy", message_handler=on_message) as client:
                assert "demo_info" not in [t.name for t in (await client.list_tools()).tools]
                application.host.env.pop("FAKE_HOST_FAIL_START")
                await client.call_tool("list_toolsets", {})
                with anyio.fail_after(5):  # arrives on the standalone GET SSE stream
                    while "notifications/tools/list_changed" not in seen:
                        await anyio.sleep(0.05)
                tools = {t.name for t in (await client.list_tools()).tools}
                assert {"demo_info", "demo_point"} <= tools
                point = await client.call_tool("demo_point", {})
                assert point.structured_content["data"] == {"x": 1.0, "y": 2.0}
    finally:
        await application.close()


async def test_idle_sessions_expire_and_sessions_are_capped(app: McpForQgisApp) -> None:
    async with (
        http_server(app, session_idle_timeout=0.5, max_sessions=1) as listener,
        httpx2.AsyncClient() as raw,
    ):
        first = await raw.post(listener.url, json=INIT, headers=authed())
        session = first.headers["mcp-session-id"]
        second = await raw.post(listener.url, json=INIT, headers=authed())
        assert second.status_code == 503  # the cap: one session at a time

        await anyio.sleep(1.5)  # idle past the timeout
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        stale = await raw.post(
            listener.url, json=ping, headers=authed(**{"mcp-session-id": session})
        )
        assert stale.status_code == 404
        again = await raw.post(listener.url, json=INIT, headers=authed())
        assert again.status_code == 200  # room again after the idle session closed


# --------------------------------------------------------------------------- binding


def test_bind_reports_busy_ports_and_tries_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    busy = blocker.getsockname()[1]
    try:
        with pytest.raises(ht.BindError, match=f"Port {busy} on 127.0.0.1 is already in use"):
            ht.bind("127.0.0.1", busy)
        monkeypatch.setattr(ht, "DEFAULT_PORT", busy)
        listener = ht.bind("127.0.0.1", None, tries=5)
        try:
            assert busy < listener.port <= busy + 4
        finally:
            listener.sock.close()
        with pytest.raises(ht.BindError, match="are all in use"):
            ht.bind("127.0.0.1", None, tries=1)
    finally:
        blocker.close()


def test_bind_is_loopback_only() -> None:
    for host in ("0.0.0.0", "::", "192.168.1.5", "example.com"):
        with pytest.raises(ht.BindError, match="loopback"):
            ht.bind(host, 0)
    listener = ht.bind("localhost", 0)
    try:
        assert listener.host == "127.0.0.1" and listener.url.startswith("http://127.0.0.1:")
    finally:
        listener.sock.close()
    if socket.has_ipv6:
        with contextlib.suppress(ht.BindError):  # some CI containers have no ::1
            six = ht.bind("::1", 0)
            assert six.url.startswith("http://[::1]:")
            six.sock.close()


def test_token_and_connection_file(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ht.TOKEN_ENV, raising=False)
    first, second = ht.make_token(), ht.make_token()
    assert first != second and len(first) >= 40  # per launch, 256 bits
    monkeypatch.setenv(ht.TOKEN_ENV, "short")
    with pytest.raises(ht.BindError, match="too short"):
        ht.make_token()
    monkeypatch.setenv(ht.TOKEN_ENV, "a-fixed-token-for-configs")
    assert ht.make_token() == "a-fixed-token-for-configs"

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    listener = ht.bind("127.0.0.1", 0)
    try:
        path = ht.connection_file(listener.port)
        ht.write_connection_file(path, listener, "secret-value")
        if os.name == "posix":  # Windows: the per-user folder's ACL keeps it private
            assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text())["url"] == listener.url
    finally:
        listener.sock.close()
