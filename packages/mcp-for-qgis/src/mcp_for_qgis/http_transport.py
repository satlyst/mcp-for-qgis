# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Streamable HTTP transport (ADR-0025, safety rules from ADR-0008 §9).

* **Loopback only.** The address must be a loopback address (127.0.0.0/8, ::1, localhost); it is
  bound explicitly, never through a wildcard default.
* **Per-launch bearer token.** Every request needs ``Authorization: Bearer <token>``. The
  token is random per launch unless ``MCP_FOR_QGIS_HTTP_BEARER`` sets one (so a client config can
  name it); it is printed to stderr and written to a user-only (0600) connection file.
* **Host and Origin checks** against DNS rebinding: ``Host`` must name this port on a loopback
  name; a browser ``Origin`` must be a loopback origin (or one passed with ``--allow-origin``).
* **Sessions** are the SDK's stateful Streamable HTTP sessions: POST for requests, a GET SSE
  stream for server notifications, DELETE to end; idle sessions are closed after
  ``session_idle_timeout`` and at most ``max_sessions`` exist at once (503 beyond that).
* **Bind failures** are reported plainly (port in use, permission, address not local). When
  no port was asked for, the next ports are tried.

All sessions share one QGIS project, as windows of one desktop QGIS would.
"""

from __future__ import annotations

import errno
import hmac
import ipaddress
import json
import logging
import os
import secrets
import signal
import socket
import sys
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)

DEFAULT_PORT = 8410
#: Ports tried after DEFAULT_PORT when no port was asked for.
PORT_TRIES = 10
#: Env var holding a fixed token. No TOKEN/KEY/AUTH in the name: Gemini CLI blanks those.
TOKEN_ENV = "MCP_FOR_QGIS_HTTP_BEARER"  # noqa: S105 - a variable name, not a secret
MCP_PATH = "/mcp"
DEFAULT_IDLE_TIMEOUT = 30 * 60.0
DEFAULT_MAX_SESSIONS = 16


class BindError(RuntimeError):
    """The server could not listen; the message says why and what to do."""


@dataclass(frozen=True)
class Listener:
    """A bound socket and the address clients use."""

    sock: socket.socket
    host: str
    port: int

    @property
    def url(self) -> str:
        """The MCP endpoint URL."""
        name = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{name}:{self.port}{MCP_PATH}"


def loopback_address(host: str) -> str:
    """The numeric loopback address for ``host``.

    Raises:
        BindError: ``host`` is not a loopback address (the HTTP transport never listens on a
            network interface).
    """
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        raise BindError(
            f"--host must be a loopback address such as 127.0.0.1 or ::1, got {host!r}."
        ) from None
    if not address.is_loopback:
        raise BindError(
            f"MCP for QGIS's HTTP transport listens on loopback only (127.0.0.1 or ::1); {host} is "
            "not a loopback address. Use stdio, or a reverse proxy with its own "
            "authentication, to reach it from elsewhere."
        )
    return str(address)


def bind(host: str, port: int | None, *, tries: int = PORT_TRIES) -> Listener:
    """Bind a listening socket on a loopback address.

    Args:
        host: Loopback address or ``localhost``.
        port: The port; ``0`` for any free port; ``None`` for DEFAULT_PORT, trying the next
            ``tries`` ports if it is taken.
        tries: Ports tried when ``port`` is None.

    Raises:
        BindError: With the reason (in use, permission denied, address not available).
    """
    address = loopback_address(host)
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    candidates = [port] if port is not None else [DEFAULT_PORT + i for i in range(tries)]
    busy: list[int] = []
    for candidate in candidates:
        sock = socket.socket(family, socket.SOCK_STREAM)
        if os.name != "nt":  # on Windows SO_REUSEADDR lets two servers share a port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((address, candidate))
            sock.listen(128)
        except OSError as exc:
            sock.close()
            if exc.errno == errno.EADDRINUSE:
                busy.append(candidate)
                continue
            raise BindError(_bind_message(address, candidate, exc)) from exc
        sock.setblocking(False)
        if busy:
            log.warning("port(s) %s busy; listening on %d", busy, sock.getsockname()[1])
        return Listener(sock, address, sock.getsockname()[1])
    if port is not None:
        raise BindError(
            f"Port {port} on {address} is already in use "
            "(another MCP for QGIS, or another program). "
            "Stop it, pass another --port, or --port 0 for any free port."
        )
    raise BindError(
        f"Ports {candidates[0]}-{candidates[-1]} on {address} are all in use. Pass --port with "
        "a free port, or --port 0 for any free port."
    )


def _bind_message(address: str, port: int, exc: OSError) -> str:
    if exc.errno == errno.EACCES:
        return (
            f"Permission denied binding {address}:{port} (ports below 1024 need privileges). "
            "Use a port above 1024."
        )
    if exc.errno == errno.EADDRNOTAVAIL:
        return f"{address} is not an address of this machine ({exc.strerror})."
    return f"Cannot listen on {address}:{port}: {exc.strerror or exc}."


def security_settings(port: int, extra_origins: Sequence[str] = ()) -> TransportSecuritySettings:
    """Host/Origin allow-lists for a server on ``port`` (DNS-rebinding protection)."""
    names = ("127.0.0.1", "localhost", "[::1]")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{n}:{port}" for n in names],
        allowed_origins=[*(f"http://{n}:*" for n in names), *extra_origins],
    )


class BearerAuth:
    """ASGI middleware: every HTTP request needs ``Authorization: Bearer <token>``."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass authorised requests (and lifespan events) on; answer the rest with 401."""
        if scope["type"] != "http":  # lifespan
            await self.app(scope, receive, send)
            return
        supplied = next((v for k, v in scope.get("headers", []) if k == b"authorization"), b"")
        if hmac.compare_digest(supplied, self._expected):
            await self.app(scope, receive, send)
            return
        reason = "missing" if not supplied else "wrong"
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32001,
                    "message": f"Unauthorized: {reason} bearer token. Send 'Authorization: "
                    f"Bearer <token>' with the token MCP for QGIS printed at start-up (or set "
                    f"{TOKEN_ENV}).",
                },
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="mcp-for-qgis"'),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def make_token() -> str:
    """The bearer token: ``MCP_FOR_QGIS_HTTP_BEARER`` if set, else 256 random bits."""
    fixed = os.environ.get(TOKEN_ENV, "").strip()
    if fixed:
        if len(fixed) < 16:
            raise BindError(f"{TOKEN_ENV} is too short; use at least 16 characters.")
        return fixed
    return secrets.token_urlsafe(32)


def connection_file(port: int) -> Path:
    """Where the URL and token are written for local clients and ``mcp-for-qgis install``."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        base = Path(runtime)
    elif sys.platform == "win32":  # pragma: no cover - Windows
        # Windows has no file modes: the file is private because the folder is. The user's
        # local application data is (by its inherited ACL); %TEMP% can be redirected to a
        # folder that other users can read.
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
    else:
        base = Path(tempfile.gettempdir()) / f"mcp-for-qgis-{_uid()}"
    return base / "mcp-for-qgis" / f"http-{port}.json"


def _uid() -> str:
    getuid = getattr(os, "getuid", None)
    return str(getuid()) if getuid else os.environ.get("USERNAME", "user")


def write_connection_file(path: Path, listener: Listener, token: str) -> None:
    """Write ``{"url", "token", "pid"}`` readable by the user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps({"url": listener.url, "token": token, "pid": os.getpid()})
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(payload)
    os.chmod(path, 0o600)


def build_asgi(
    server: Any,
    *,
    port: int,
    token: str,
    session_idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
    max_sessions: int | None = DEFAULT_MAX_SESSIONS,
    allow_origins: Sequence[str] = (),
) -> ASGIApp:
    """The ASGI app: the SDK's Streamable HTTP app behind the bearer check."""
    starlette = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        transport_security=security_settings(port, allow_origins),
        session_idle_timeout=session_idle_timeout,
        max_sessions=max_sessions,
    )
    return BearerAuth(starlette, token)


async def serve(
    app: Any,
    listener: Listener,
    *,
    mode: Any = "progressive",
    token: str,
    session_idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
    max_sessions: int | None = DEFAULT_MAX_SESSIONS,
    allow_origins: Sequence[str] = (),
    skills_dirs: Sequence[str] = (),
) -> None:
    """Serve MCP over Streamable HTTP on ``listener`` until interrupted."""
    import uvicorn

    from mcp_for_qgis import skills as skill_files
    from mcp_for_qgis.mcp_server import build_server

    guides = skill_files.load(skill_files.search_path(skills_dirs))
    server = build_server(app, mode=mode, skills=guides)
    asgi = build_asgi(
        server,
        port=listener.port,
        token=token,
        session_idle_timeout=session_idle_timeout,
        max_sessions=max_sessions,
        allow_origins=allow_origins,
    )
    info = connection_file(listener.port)
    write_connection_file(info, listener, token)
    print(
        f"MCP for QGIS server (Streamable HTTP) at {listener.url}\n"
        f"  header: Authorization: Bearer {token}\n"
        f"  connection file (user-only): {info}",
        file=sys.stderr,
        flush=True,
    )
    config = uvicorn.Config(asgi, log_level="warning", lifespan="on", access_log=False)
    app.start_in_background()
    # uvicorn shuts down gracefully on SIGINT/SIGTERM, then re-raises the signal. With the
    # default SIGTERM action that kills the process before the cleanup below; make it an
    # exception instead, so the connection file is removed and QGIS is stopped.
    # Windows has no SIGTERM between processes: Ctrl+Break (CTRL_BREAK_EVENT) is its polite stop.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _raise_interrupt)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _raise_interrupt)
    try:
        await uvicorn.Server(config).serve(sockets=[listener.sock])
    finally:
        info.unlink(missing_ok=True)
        await app.close()


def _raise_interrupt(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


__all__ = [
    "DEFAULT_PORT",
    "MCP_PATH",
    "TOKEN_ENV",
    "BearerAuth",
    "BindError",
    "Listener",
    "bind",
    "build_asgi",
    "connection_file",
    "loopback_address",
    "make_token",
    "security_settings",
    "serve",
]
