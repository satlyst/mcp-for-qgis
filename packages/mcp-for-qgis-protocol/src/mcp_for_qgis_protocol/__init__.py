# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""MCP for QGIS Host Protocol and tool-definition SDK.

This package is the shared contract between the MCP for QGIS server and any MCP for QGIS host (the
headless QGIS worker or the QGIS Desktop plugin). It is pure standard library so that it can
be vendored into the QGIS plugin, and MIT-licensed so that other tools can implement the
protocol too (see ADR-0031).

Contents:

* :mod:`mcp_for_qgis_protocol.jsonrpc` and :mod:`mcp_for_qgis_protocol.framing`: the wire format.
* :mod:`mcp_for_qgis_protocol.schema`: JSON Schema generation from Python type hints and docstrings.
* :mod:`mcp_for_qgis_protocol.validation`: a small JSON Schema validator for tool arguments.
* :mod:`mcp_for_qgis_protocol.tooling`: the ``@tool`` decorator, :class:`Toolset`, results and
  errors.
* :mod:`mcp_for_qgis_protocol.registry`: :class:`ToolRegistry`, name resolution and dispatch.
"""

from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError, ToolError
from mcp_for_qgis_protocol.registry import ToolRegistry
from mcp_for_qgis_protocol.schema import Param, Ref, ref_kinds
from mcp_for_qgis_protocol.tooling import (
    CallContext,
    Image,
    Severity,
    ToolResult,
    Toolset,
    ToolSpec,
    Warning,
    tool,
)

__version__ = "0.1.0.dev0"  # x-release-please-version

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
