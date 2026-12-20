# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The headless host as a real subprocess speaking the protocol over stdio."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_for_qgis_protocol import framing, jsonrpc

pytestmark = pytest.mark.qgis


def test_headless_host_roundtrip(data_dir: Path) -> None:
    env = {**os.environ, "PYTHONNOUSERSITE": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_for_qgis_host.headless"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    requests = [
        jsonrpc.request(1, "host.hello", {"protocol_versions": [1]}),
        jsonrpc.request(2, "tools.list"),
        jsonrpc.request(
            3,
            "tools.call",
            {"name": "layers.add", "arguments": {"source": str(data_dir / "dem_utm.tif")}},
        ),
        jsonrpc.request(4, "tools.call", {"name": "project.info"}),
        jsonrpc.request(5, "host.shutdown"),
    ]
    out, err = proc.communicate(b"".join(framing.encode(r) for r in requests), timeout=90)
    assert proc.returncode == 0, err.decode()[-2000:]
    replies: list[dict[str, Any]] = [framing.decode(line) for line in out.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]  # nothing else leaked onto stdout
    host = replies[0]["result"]["host"]
    assert host["mode"] == "headless"
    assert host["qgis_version_int"] >= 34000  # supported: QGIS 3.40+ including 4.x
    tool_names = {t["name"] for ts in replies[1]["result"]["toolsets"] for t in ts["tools"]}
    assert "layers.add" in tool_names
    assert replies[2]["result"]["data"]["crs"]["authid"] == "EPSG:32644"
    assert replies[3]["result"]["data"]["layer_count"] == 1
