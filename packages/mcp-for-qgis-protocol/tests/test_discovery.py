# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
from __future__ import annotations

import os
import socket
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from mcp_for_qgis_protocol import discovery
from mcp_for_qgis_protocol.discovery import DiscoveryError, Instance


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MCP_FOR_QGIS_DESKTOP_DIR", str(tmp_path / "desk"))
    return tmp_path / "desk"


@pytest.fixture
def listener() -> Iterator[int]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    yield sock.getsockname()[1]
    sock.close()


def test_write_read_and_permissions(folder: Path, listener: int) -> None:
    inst = Instance(
        name="QGIS", pid=os.getpid(), port=listener, token="secret", qgis_version="3.44"
    )
    path = discovery.write(inst)
    assert path == folder / f"{os.getpid()}.json"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    back = discovery.read(path)
    assert back == inst and back is not None and back.path == str(path)
    assert "token" not in back.public()
    assert discovery.choose().token == "secret"
    discovery.remove()
    assert not path.exists()


def test_stale_and_unreachable_are_skipped(folder: Path, listener: int) -> None:
    dead = Instance(name="old", pid=2**22 + 12345, port=listener, token="t")
    discovery.write(dead)
    assert discovery.instances() == []
    assert not (folder / f"{dead.pid}.json").exists()  # cleaned
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    discovery.write(Instance(name="mine", pid=os.getpid(), port=port, token="t"))
    assert discovery.instances() == []
    assert len(discovery.instances(check_port=False)) == 1
    (folder / "junk.json").write_text("{not json")
    assert len(discovery.instances(check_port=False)) == 1


def test_choose_messages(folder: Path, listener: int) -> None:
    with pytest.raises(DiscoveryError, match="No QGIS Desktop"):
        discovery.choose()
    discovery.write(Instance(name="a", pid=os.getpid(), port=listener, token="t", started=1))
    parent = os.getppid()
    discovery.write(Instance(name="b", pid=parent, port=listener, token="u", started=2))
    with pytest.raises(DiscoveryError, match="2 QGIS instances"):
        discovery.choose()
    assert discovery.choose("a").token == "t"
    assert discovery.choose(str(parent)).name == "b"
    with pytest.raises(DiscoveryError, match="No QGIS instance named 'c'"):
        discovery.choose("c")
    assert [i.name for i in discovery.instances()] == ["b", "a"]  # newest first
