# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""Error codes and exception types shared by hosts and the server."""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ErrorCode(IntEnum):
    """JSON-RPC 2.0 error codes, plus MCP for QGIS codes in the implementation-defined range."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    # MCP for QGIS (-32000 .. -32099)
    PROTOCOL_VERSION_UNSUPPORTED = -32001
    UNAUTHORIZED = -32002
    HOST_BUSY = -32003
    HOST_UNAVAILABLE = -32004
    TIMEOUT = -32005


class ProtocolError(Exception):
    """A malformed or unexpected protocol message (transport level, not a tool failure)."""

    def __init__(self, code: ErrorCode, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ToolError(Exception):
    """A tool failed in a way the agent can understand and act on.

    Raise this from tool code instead of returning error strings. The registry turns it into an
    error result (``is_error: true``) that the agent sees as data, not as a crash.

    Args:
        message: What went wrong, in plain words ("No layer named 'rivers'").
        code: Short machine-readable code, e.g. ``"not_found"``, ``"invalid_arguments"``.
        hint: What the agent should do next ("Layers are: dem, roads").
        details: Extra structured data (valid choices, offending values).
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "tool_error",
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        """Return the wire form of this error."""
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out
