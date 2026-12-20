# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""JSON-RPC 2.0 message helpers for the MCP for QGIS Host Protocol.

Methods (server → host):

========================  ===========================================================
``host.hello``            Handshake: ``{protocol_versions, client, token?}`` → host info
``host.ping``             Liveness check → ``{}``
``host.shutdown``         Ask the host to exit cleanly → ``{}``
``tools.list``            → ``{toolsets: [...]}`` (names, descriptions, schemas)
``tools.call``            ``{name, arguments, call_id?}`` → tool result
``tools.cancel``          ``{call_id}`` → ``{cancelled}``; asks a running call to stop.
                          Only hosts that read messages during a call act on it in time
                          (they say ``cancel: true`` in their host info).
========================  ===========================================================

Notifications (host → server) are reserved for progress, logs and catalogue changes.
"""

from __future__ import annotations

from typing import Any

from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError

JSONRPC = "2.0"

Message = dict[str, Any]


def request(id_: int | str, method: str, params: dict[str, Any] | None = None) -> Message:
    """Build a request message."""
    msg: Message = {"jsonrpc": JSONRPC, "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def notification(method: str, params: dict[str, Any] | None = None) -> Message:
    """Build a notification (a request without an id; no response expected)."""
    msg: Message = {"jsonrpc": JSONRPC, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def response(id_: int | str | None, result: Any) -> Message:
    """Build a success response."""
    return {"jsonrpc": JSONRPC, "id": id_, "result": result}


def error_response(
    id_: int | str | None, code: ErrorCode | int, message: str, data: Any = None
) -> Message:
    """Build an error response."""
    err: dict[str, Any] = {"code": int(code), "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC, "id": id_, "error": err}


def validate_message(msg: Any) -> Message:
    """Check the JSON-RPC envelope of a decoded message and return it.

    Raises:
        ProtocolError: If the message is not a valid JSON-RPC 2.0 request, notification or
            response.
    """
    if not isinstance(msg, dict):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "message must be a JSON object")
    if msg.get("jsonrpc") != JSONRPC:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "missing or wrong 'jsonrpc' (want '2.0')")
    if "method" in msg:
        if not isinstance(msg["method"], str) or not msg["method"]:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "'method' must be a non-empty string")
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "'params' must be an object")
    elif "result" in msg or "error" in msg:
        if "id" not in msg:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "response without 'id'")
    else:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "neither a request nor a response")
    if "id" in msg and msg["id"] is not None and not isinstance(msg["id"], (int, str)):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "'id' must be an integer or string")
    return msg


def is_request(msg: Message) -> bool:
    """True for a request that expects a response."""
    return "method" in msg and "id" in msg


def is_notification(msg: Message) -> bool:
    """True for a notification (no response expected)."""
    return "method" in msg and "id" not in msg


def is_response(msg: Message) -> bool:
    """True for a response (success or error)."""
    return "method" not in msg and ("result" in msg or "error" in msg)
