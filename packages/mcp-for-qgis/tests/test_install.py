# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""``mcp-for-qgis install``: client config entries, merging, conflicts and user-scope CLIs."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from mcp_for_qgis import install as inst
from mcp_for_qgis.cli import main

STDIO = inst.Launch("stdio", command="/venv/bin/python", args=("-m", "mcp_for_qgis", "serve"))
HTTP = inst.Launch("http", url="http://127.0.0.1:8410/mcp")


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def test_entries_follow_each_clients_format() -> None:
    assert inst.entry("claude-code", STDIO)["type"] == "stdio"
    assert inst.entry("claude-code", HTTP) == {
        "type": "http",  # without it Claude Code reads the entry as stdio
        "url": "http://127.0.0.1:8410/mcp",
        "headers": {"Authorization": "Bearer ${MCP_FOR_QGIS_HTTP_BEARER}"},
    }
    assert inst.entry("cursor", HTTP)["headers"]["Authorization"].endswith(
        "${env:MCP_FOR_QGIS_HTTP_BEARER}"
    )
    assert inst.entry("vscode", HTTP)["type"] == "http"
    codex = inst.entry("codex", STDIO)
    assert codex["startup_timeout_sec"] >= 60  # Codex waits 10 s by default; QGIS is slower
    assert inst.entry("codex", HTTP)["bearer_token_env_var"] == "MCP_FOR_QGIS_HTTP_BEARER"
    gemini = inst.entry("gemini", HTTP)
    assert gemini["type"] == "http" and gemini["url"].endswith("/mcp")
    assert "TOKEN" not in gemini["headers"]["Authorization"]  # Gemini blanks *TOKEN* vars


@pytest.mark.parametrize(
    ("client", "relative", "key"),
    [
        ("claude-code", ".mcp.json", "mcpServers"),
        ("cursor", ".cursor/mcp.json", "mcpServers"),
        ("vscode", ".vscode/mcp.json", "servers"),
        ("gemini", ".gemini/settings.json", "mcpServers"),
    ],
)
def test_json_clients_merge_and_refuse_conflicts(
    tmp_path: Path, client: str, relative: str, key: str
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({key: {"other": {"command": "x"}}, "theme": "dark"}))
    message = inst.install(client, scope="project", project_dir=tmp_path, launch=STDIO)
    assert f"Added 'mcp-for-qgis' to {path}" in message
    data = read(path)
    assert data["theme"] == "dark" and data[key]["other"] == {"command": "x"}
    assert data[key]["mcp-for-qgis"]["command"] == "/venv/bin/python"

    inst.install(client, scope="project", project_dir=tmp_path, launch=STDIO)  # idempotent
    with pytest.raises(inst.InstallError, match="already has a different 'mcp-for-qgis'"):
        inst.install(client, scope="project", project_dir=tmp_path, launch=HTTP)
    inst.install(client, scope="project", project_dir=tmp_path, launch=HTTP, force=True)
    assert "url" in read(path)[key]["mcp-for-qgis"]
    inst.install(client, scope="project", project_dir=tmp_path, launch=STDIO, name="mcp-for-qgis-2")
    assert set(read(path)[key]) == {"other", "mcp-for-qgis", "mcp-for-qgis-2"}


def test_files_with_comments_are_not_rewritten(tmp_path: Path) -> None:
    path = tmp_path / ".vscode" / "mcp.json"
    path.parent.mkdir()
    original = '{\n  // my servers\n  "servers": {}\n}\n'
    path.write_text(original)
    with pytest.raises(inst.InstallError, match="not plain JSON") as caught:
        inst.install("vscode", scope="project", project_dir=tmp_path, launch=STDIO)
    assert '"mcp-for-qgis"' in str(caught.value)  # the entry to paste by hand
    assert path.read_text() == original


def test_codex_toml_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Path.home() on Windows
    path = tmp_path / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        'model = "o5"\n\n[mcp_servers.other]\ncommand = "x"\n\n'
        '[mcp_servers.mcp-for-qgis]\ncommand = "old"\n\n[mcp_servers.mcp-for-qgis.env]\nA = "1"\n\n'
        '[profiles.fast]\nmodel = "mini"\n'
    )
    with pytest.raises(inst.InstallError, match=r"different \[mcp_servers\.mcp-for-qgis\]"):
        inst.install("codex", scope="user", project_dir=tmp_path, launch=STDIO)
    inst.install("codex", scope="user", project_dir=tmp_path, launch=STDIO, force=True)
    text = path.read_text()
    assert 'command = "old"' not in text and "[mcp_servers.mcp-for-qgis.env]" not in text
    assert '[mcp_servers.other]\ncommand = "x"' in text and "[profiles.fast]" in text
    assert 'args = ["-m", "mcp_for_qgis", "serve"]' in text and "startup_timeout_sec = 120" in text
    if sys.version_info >= (3, 11):
        import tomllib

        parsed = tomllib.loads(text)
        assert parsed["mcp_servers"]["mcp-for-qgis"]["command"] == "/venv/bin/python"
        assert parsed["profiles"]["fast"]["model"] == "mini"
    before = path.read_text()
    inst.install("codex", scope="user", project_dir=tmp_path, launch=STDIO)  # idempotent
    assert path.read_text() == before


def fake_cli(folder: Path, name: str) -> Path:
    """A stand-in for a client's CLI that logs its arguments, one call per line."""
    log = folder / f"{name}.log"
    if os.name == "nt":  # a batch file, as code.cmd and an npm-installed claude.cmd are
        logger = folder / "log_args.py"
        logger.write_text(
            "import sys\nwith open(sys.argv[1], 'a') as f:\n"
            "    f.write(' '.join(sys.argv[2:]) + '\\n')\n"
        )
        script = folder / f"{name}.cmd"
        script.write_text(f'@"{sys.executable}" "{logger}" "{log}" %*\n')
        return log
    script = folder / name
    script.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return log


def test_user_scope_uses_the_client_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claude_log, code_log = fake_cli(tmp_path, "claude"), fake_cli(tmp_path, "code")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("MCP_FOR_QGIS_USER_PATH", raising=False)  # never the user's real claude
    inst.install("claude-code", scope="user", project_dir=tmp_path, launch=STDIO, force=True)
    calls = claude_log.read_text().splitlines()
    assert calls[0] == "mcp remove mcp-for-qgis -s user"
    assert calls[1].startswith("mcp add-json mcp-for-qgis {") and calls[1].endswith("--scope user")
    # the entry arrives whole, also through a batch file's %* on Windows
    sent = json.loads(calls[1][len("mcp add-json mcp-for-qgis ") : -len(" --scope user")])
    assert sent == inst.entry("claude-code", STDIO)
    inst.install("vscode", scope="user", project_dir=tmp_path, launch=HTTP)
    assert '"name": "mcp-for-qgis"' in code_log.read_text()

    # the user's PATH wins over the one QGIS's launcher leaves a Windows process with
    monkeypatch.setenv("MCP_FOR_QGIS_USER_PATH", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "qgis-only"))
    inst.install("claude-code", scope="user", project_dir=tmp_path, launch=STDIO, force=True)
    assert len(claude_log.read_text().splitlines()) == 4
    monkeypatch.delenv("MCP_FOR_QGIS_USER_PATH")

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(inst.InstallError, match=r"not on PATH\. Run this yourself"):
        inst.install("claude-code", scope="user", project_dir=tmp_path, launch=STDIO)


def test_batch_file_cli_refuses_what_cmd_would_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows: code.cmd and an npm claude.cmd pass arguments through cmd.exe."""
    monkeypatch.setattr(inst.shutil, "which", lambda name, path=None: f"C:/tools/{name}.CMD")
    ran: list[list[str]] = []
    monkeypatch.setattr(inst, "_client_cli", lambda argv, env: ran.append(argv))
    risky = inst.Launch("stdio", command="C:/R&D/python.exe", args=("-m", "mcp_for_qgis", "serve"))
    with pytest.raises(inst.InstallError, match=r"batch file.*Run this yourself"):
        inst.install("claude-code", scope="user", project_dir=tmp_path, launch=risky)
    assert ran == []  # nothing was run, not even the removal of the old entry


def test_cli_print_and_unsupported_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["install", "--client", "cursor", "--transport", "http", "--print",
         "--project-dir", str(tmp_path)]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0 and "Would add to" in out and "${env:MCP_FOR_QGIS_HTTP_BEARER}" in out
    assert not (tmp_path / ".cursor").exists()
    code = main(["install", "--client", "claude-code", "--transport", "http", "--name", "bad name"])
    assert code == 1 and "--name may hold" in capsys.readouterr().err
