# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Policy files: reading, merging (a project may only tighten) and errors."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mcp_for_qgis.policy import HOST_ENV, Policy, PolicyError, load, merge


def write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_no_files_means_allow(tmp_path: Path) -> None:
    policy = load(project_dir=str(tmp_path), user_file=str(tmp_path / "none.toml"))
    assert policy == Policy()
    assert policy.mode == "allow" and policy.allowed_paths is None and not policy.python


def test_user_file_and_flags(tmp_path: Path) -> None:
    user = write(
        tmp_path / "user.toml",
        """
[permissions]
mode = "ask"
python = false
[tools]
blocked = ["db.execute"]
""",
    )
    policy = load(project_dir=str(tmp_path), user_file=user)
    assert policy.mode == "ask" and policy.blocked("db.execute") == "db.execute"
    assert policy.blocked("db_execute") == "db.execute"  # MCP spelling too
    flagged = load(project_dir=str(tmp_path), user_file=user, mode="allow", allow_python=True)
    assert flagged.mode == "allow" and flagged.python  # the command line speaks for the user


def test_project_can_only_tighten(tmp_path: Path) -> None:
    (tmp_path / "gis").mkdir()
    (tmp_path / "gis" / "out").mkdir()
    user = write(
        tmp_path / "user.toml",
        f"""
[permissions]
mode = "allow"
python = true
[paths]
allowed = ["{(tmp_path / "gis").as_posix()}"]
[layers]
protected = ["parcels"]
""",
    )
    project_dir = tmp_path / "gis"
    write(
        project_dir / "mcp-for-qgis.toml",
        """
[permissions]
mode = "read-only"
python = true
network = false
[paths]
allowed = ["./out", "/etc"]
[tools]
blocked = ["layers.*"]
[layers]
protected = ["roads"]
""",
    )
    policy = load(project_dir=str(project_dir), user_file=user)
    assert policy.mode == "read-only"
    assert policy.python  # the user enabled it; the project's true adds nothing
    assert policy.network is False
    assert policy.allowed_paths == (os.path.realpath(project_dir / "out"),)  # /etc is not inside
    assert policy.protected_layers == ("parcels", "roads")
    assert policy.blocked("layers.remove") == "layers.*"
    assert len(policy.sources) == 2


def test_project_cannot_enable_python_or_network(tmp_path: Path) -> None:
    user = write(tmp_path / "user.toml", "[permissions]\nnetwork = false\n")
    write(
        tmp_path / "mcp-for-qgis.toml",
        '[permissions]\npython = true\nnetwork = true\nmode = "allow"\n',
    )
    policy = load(project_dir=str(tmp_path), user_file=user)
    assert not policy.python and not policy.network


def test_absent_keys_change_nothing() -> None:
    user = Policy(python=True)
    project = Policy(mode="ask")  # no explicit python/network
    merged = merge(user, project)
    assert merged.python and merged.network and merged.mode == "ask"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[permisions]\nmode='ask'\n", "unknown section"),
        ("[permissions]\nmode='maybe'\n", "mode must be"),
        ("[permissions]\nmood='ask'\n", "unknown key"),
        ("[permissions]\npython='yes'\n", "true or false"),
        ("[tools]\nblocked='db.execute'\n", "list of strings"),
        ("[permissions\n", "Cannot read"),
    ],
)
def test_bad_files_refuse_to_start(tmp_path: Path, text: str, message: str) -> None:
    path = write(tmp_path / "mcp-for-qgis.toml", text)
    with pytest.raises(PolicyError, match=message):
        load(project_file=path, user_file=str(tmp_path / "none.toml"))


def test_named_project_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="does not exist"):
        load(project_file=str(tmp_path / "missing.toml"), user_file=str(tmp_path / "x.toml"))


def test_host_env(tmp_path: Path) -> None:
    policy = Policy(mode="ask", python=True, allowed_paths=("/data",), protected_layers=("a",))
    env = json.loads(policy.host_env()[HOST_ENV])
    assert env == {"protected_layers": ["a"], "write_roots": ["/data"], "python": True,
                   "network": True}  # fmt: skip
    assert json.loads(Policy().host_env()[HOST_ENV])["write_roots"] is None
