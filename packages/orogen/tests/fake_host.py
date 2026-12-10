# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""A protocol-correct host with no QGIS, for server tests. Run as a script."""

from __future__ import annotations

import os
import sys
import time
from typing import Literal

from orogen_protocol import (
    CallContext,
    Severity,
    ToolError,
    ToolRegistry,
    ToolResult,
    Toolset,
    tool,
)
from orogen_protocol.dispatcher import HostDispatcher, serve_stream


class Demo(Toolset):
    name = "demo"
    description = "Demo tools for tests."

    @tool(read_only=True, idempotent=True)
    def info(self) -> dict[str, int]:
        """Project info stand-in."""
        return {"layer_count": 0}

    @tool(read_only=True)
    def slope(self, units: Literal["degrees", "meters"] = "meters") -> ToolResult[dict[str, float]]:
        """Compute slope (fake).

        Args:
            units: CRS units of the input.
        """
        result: ToolResult[dict[str, float]] = ToolResult(data={"max_slope": 89.9})
        if units == "degrees":
            result.warn("geographic_crs", "Slope on degrees is wrong.", Severity.CRITICAL)
        return result

    @tool(destructive=True)
    def crash(self) -> None:
        """Kill the host process."""
        sys.stdout.flush()
        os._exit(3)

    @tool(read_only=True)
    def sleep(self, seconds: float, ctx: CallContext) -> dict[str, float]:
        """Sleep, reporting progress.

        Args:
            seconds: How long.
        """
        ctx.report_progress(0, seconds, "sleeping")
        time.sleep(seconds)
        return {"slept": seconds}

    @tool(read_only=True)
    def fail(self) -> None:
        """Raise a tool error."""
        raise ToolError("Layer missing.", code="not_found", hint="Load it first.")

    @tool(read_only=True)
    def noisy(self) -> dict[str, bool]:
        """Write garbage to stderr."""
        print("some library chatter", file=sys.stderr, flush=True)
        return {"ok": True}


class Layers(Toolset):
    name = "layers"
    description = "Layer tools."

    @tool(read_only=True)
    def list(self) -> list[str]:
        """List layers."""
        return ["dem"]

    @tool(destructive=False)
    def add(self, source: str) -> dict[str, str]:
        """Add a layer from a file.

        Args:
            source: Absolute path.
        """
        return {"added": source}


def main() -> None:
    if os.environ.get("FAKE_HOST_FAIL_START"):
        print("cannot import qgis.core", file=sys.stderr)
        sys.exit(1)
    reg = ToolRegistry()
    reg.register(Demo())
    reg.register(Layers())
    disp = HostDispatcher(reg, {"name": "fake-host", "mode": "test", "qgis_version": "0"})
    serve_stream(disp, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
