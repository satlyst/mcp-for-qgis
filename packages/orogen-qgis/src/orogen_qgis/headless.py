# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Headless host: a QGIS process that serves the Orogen Host Protocol on stdin/stdout.

Started by the Orogen server (``python -m orogen_qgis.headless``). Protocol frames go to the
original stdout; everything else that QGIS, GDAL or Python libraries print is redirected to
stderr, so stray output can never corrupt the protocol stream.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import BinaryIO

from orogen_protocol.dispatcher import HostDispatcher, serve_stream
from orogen_protocol.registry import ToolRegistry
from orogen_qgis import policy, runtime, safety
from orogen_qgis.toolsets import default_toolsets
from orogen_qgis.toolsets.python import PythonToolset

log = logging.getLogger("orogen_qgis")


def claim_stdout() -> BinaryIO:
    """Reserve the real stdout for protocol frames and point fd 1 at stderr.

    C libraries (GDAL, Qt, GRASS) write to file descriptor 1 directly, so redirecting
    ``sys.stdout`` alone is not enough.
    """
    sys.stdout.flush()
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(proto_fd, "wb", buffering=0)


def build_registry() -> ToolRegistry:
    """Create the registry with every built-in toolset."""
    registry = ToolRegistry()
    for toolset in default_toolsets():
        registry.register(toolset)
    if policy.current().python:
        registry.register(PythonToolset())
    safety.install(registry)
    return registry


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``orogen-qgis-host``."""
    parser = argparse.ArgumentParser(prog="orogen-qgis-host", description=__doc__)
    parser.add_argument("--log-level", default=os.environ.get("OROGEN_LOG_LEVEL", "WARNING"))
    args = parser.parse_args(argv)

    proto_out = claim_stdout()
    logging.basicConfig(
        level=args.log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s orogen-qgis %(levelname)s %(name)s: %(message)s",
    )
    runtime.start_qgis()
    try:
        dispatcher = HostDispatcher(build_registry(), runtime.host_info("headless"))
        log.info("headless host ready (%d tools)", len(dispatcher.registry))
        serve_stream(dispatcher, sys.stdin.buffer, proto_out)
    finally:
        runtime.stop_qgis()
    return 0


if __name__ == "__main__":
    sys.exit(main())
