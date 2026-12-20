# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""Host side of the MCP for QGIS Host Protocol: turns JSON-RPC messages into registry calls.

Any host (the headless QGIS worker, the QGIS Desktop plugin, a test double) wraps a
:class:`~mcp_for_qgis_protocol.registry.ToolRegistry` in a :class:`HostDispatcher` and feeds it
messages from its transport.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from typing import Any, BinaryIO

from mcp_for_qgis_protocol import framing, jsonrpc
from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError
from mcp_for_qgis_protocol.registry import ToolRegistry
from mcp_for_qgis_protocol.tooling import CallContext

log = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = (1,)

#: ``around_call(name, arguments, params, run) -> wire result`` (see :class:`HostDispatcher`).
AroundCall = Callable[[str, Any, dict[str, Any], Callable[[], dict[str, Any]]], dict[str, Any]]


class HostDispatcher:
    """Handles protocol messages for one host.

    Args:
        registry: The tools this host offers.
        host_info: Facts about the host returned by ``host.hello`` (name, version, mode,
            QGIS version, ...).
        token: If set, ``host.hello`` must present it and no other method works before a
            successful hello. Used by socket transports; stdio pipes need no token.
        notify: Where host → server notifications (progress) go.
        around_call: Wraps every ``tools.call``: called with the tool name, its arguments,
            the request's params (which may carry ``confirm``) and a function that runs the
            call. It returns the wire result, so it can refuse (pause, approval declined) or
            add to the result. The QGIS Desktop host uses it; headless hosts do not.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        host_info: dict[str, Any],
        token: str | None = None,
        notify: Callable[[dict[str, Any]], None] | None = None,
        around_call: AroundCall | None = None,
    ) -> None:
        self.registry = registry
        self.around_call = around_call
        self.host_info = host_info
        self._token = token
        self._authenticated = token is None
        self._notify = notify
        self.shutdown_requested = False
        #: The params of the last successful ``host.hello`` (client name, policy...).
        self.hello_params: dict[str, Any] = {}
        #: Calls in progress by call id (more than one only if a host handles messages
        #: while a call runs, as the QGIS Desktop host does).
        self._calls: dict[str, CallContext] = {}

    def set_notifier(self, notify: Callable[[dict[str, Any]], None] | None) -> None:
        """Set where host → server notifications (progress) are sent."""
        self._notify = notify

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """Process one decoded message; return the response, or ``None`` for notifications."""
        try:
            msg = jsonrpc.validate_message(msg)
        except ProtocolError as exc:
            return jsonrpc.error_response(None, exc.code, exc.message)
        if not jsonrpc.is_request(msg) and not jsonrpc.is_notification(msg):
            return None  # hosts ignore stray responses
        msg_id = msg.get("id")
        method = msg["method"]
        params = msg.get("params") or {}
        try:
            if method != "host.hello" and not self._authenticated:
                raise ProtocolError(ErrorCode.UNAUTHORIZED, "call host.hello with the token first")
            result = self._dispatch(method, params, msg_id)
        except ProtocolError as exc:
            if msg_id is None:
                return None
            return jsonrpc.error_response(msg_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # never let one bad message kill the host
            log.exception("host failed handling %s", method)
            if msg_id is None:
                return None
            return jsonrpc.error_response(
                msg_id, ErrorCode.INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"
            )
        return None if msg_id is None else jsonrpc.response(msg_id, result)

    def _dispatch(self, method: str, params: dict[str, Any], msg_id: Any) -> Any:
        if method == "host.hello":
            return self._hello(params)
        if method == "host.ping":
            return {}
        if method == "host.shutdown":
            self.shutdown_requested = True
            return {}
        if method == "tools.list":
            return {"toolsets": [ts.to_dict() for ts in self.registry.toolsets()]}
        if method == "tools.call":
            name = params.get("name")
            if not isinstance(name, str):
                raise ProtocolError(ErrorCode.INVALID_PARAMS, "tools.call needs a string 'name'")
            arguments = params.get("arguments")
            call_id = str(params.get("call_id", msg_id))
            ctx = CallContext(call_id=call_id, progress=self._progress_sender(call_id))
            self._calls[call_id] = ctx
            try:
                if self.around_call is None:
                    return self.registry.call(name, arguments, ctx)
                return self.around_call(
                    name, arguments, params, lambda: self.registry.call(name, arguments, ctx)
                )
            finally:
                self._calls.pop(call_id, None)
        if method == "tools.cancel":
            return {"cancelled": self.cancel(str(params.get("call_id")))}
        raise ProtocolError(ErrorCode.METHOD_NOT_FOUND, f"unknown method '{method}'")

    def cancel(self, call_id: str) -> bool:
        """Ask the running call ``call_id`` to stop (``tools.cancel``); False if not running.

        Only a host that reads messages while a call runs can receive this in time. The tool
        sees it as ``CallContext.cancelled``.
        """
        ctx = self._calls.get(call_id)
        if ctx is None:
            return False
        ctx.cancel()
        return True

    def _hello(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._token is not None:
            presented = params.get("token")
            if not isinstance(presented, str) or not hmac.compare_digest(presented, self._token):
                raise ProtocolError(ErrorCode.UNAUTHORIZED, "bad or missing token")
            self._authenticated = True
        offered = params.get("protocol_versions") or [1]
        common = [v for v in offered if v in SUPPORTED_PROTOCOL_VERSIONS]
        if not common:
            raise ProtocolError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"no common protocol version; host supports {list(SUPPORTED_PROTOCOL_VERSIONS)}",
                {"supported": list(SUPPORTED_PROTOCOL_VERSIONS)},
            )
        self.hello_params = dict(params)
        self.hello_params.pop("token", None)
        return {"protocol_version": max(common), "host": self.host_info}

    def _progress_sender(
        self, call_id: str
    ) -> Callable[[float, float | None, str | None], None] | None:
        if self._notify is None:
            return None
        notify = self._notify

        def send(progress: float, total: float | None, message: str | None) -> None:
            notify(
                jsonrpc.notification(
                    "progress",
                    {"call_id": call_id, "progress": progress, "total": total, "message": message},
                )
            )

        return send


def serve_stream(dispatcher: HostDispatcher, reader: BinaryIO, writer: BinaryIO) -> None:
    """Serve framed messages from ``reader`` to ``writer`` until EOF or ``host.shutdown``.

    Blocking and single-threaded: each request is handled to completion before the next is read.
    """

    def write(msg: dict[str, Any]) -> None:
        writer.write(framing.encode(msg))
        writer.flush()

    dispatcher.set_notifier(write)
    for line in reader:
        if not line.strip():
            continue
        try:
            msg = framing.decode(line)
        except ProtocolError as exc:
            write(jsonrpc.error_response(None, exc.code, exc.message))
            continue
        reply = dispatcher.handle(msg)
        if reply is not None:
            write(reply)
        if dispatcher.shutdown_requested:
            break
