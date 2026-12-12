# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""Orogen Host Protocol and tool-definition SDK.

This package is the shared contract between the Orogen server and any Orogen host (the
headless QGIS worker or the QGIS Desktop plugin). It is pure standard library so that it can
be vendored into the QGIS plugin, and MIT-licensed so that both the GPL host and the
proprietary server can use it (see ADR-0011).

Contents:

* :mod:`orogen_protocol.jsonrpc` and :mod:`orogen_protocol.framing`: the wire format.
* :mod:`orogen_protocol.schema`: JSON Schema generation from Python type hints and docstrings.
* :mod:`orogen_protocol.validation`: a small JSON Schema validator for tool arguments.
* :mod:`orogen_protocol.tooling`: the ``@tool`` decorator, :class:`Toolset`, results and errors.
* :mod:`orogen_protocol.registry`: :class:`ToolRegistry`, name resolution and dispatch.
"""

from orogen_protocol.errors import ErrorCode, ProtocolError, ToolError
from orogen_protocol.registry import ToolRegistry
from orogen_protocol.schema import Param, Ref, ref_kinds
from orogen_protocol.tooling import (
    CallContext,
    Image,
    Severity,
    ToolResult,
    Toolset,
    ToolSpec,
    Warning,
    tool,
)

__version__ = "0.1.0.dev0"

#: Wire protocol version spoken by this package. Bumped on breaking changes only.
PROTOCOL_VERSION = 1

__all__ = [
    "PROTOCOL_VERSION",
    "CallContext",
    "ErrorCode",
    "Image",
    "Param",
    "ProtocolError",
    "Ref",
    "Severity",
    "ToolError",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "Toolset",
    "Warning",
    "__version__",
    "ref_kinds",
    "tool",
]
