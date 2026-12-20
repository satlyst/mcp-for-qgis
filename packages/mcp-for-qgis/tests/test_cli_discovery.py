# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
from __future__ import annotations

import os
import sys
from typing import Any

import pytest

from mcp_for_qgis import __version__
from mcp_for_qgis.cli import host_command, main
from mcp_for_qgis.discovery import candidates, find_qgis_python, probe


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"mcp-for-qgis {__version__}"
    with pytest.raises(SystemExit):
        main(["--version"])


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "serve" in capsys.readouterr().out


def test_host_command() -> None:
    assert host_command("/py") == ["/py", "-m", "mcp_for_qgis_host.headless"]


def test_candidates_order_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_FOR_QGIS_QGIS_PYTHON", sys.executable)
    found = candidates("/opt/qgis/python3")
    assert found[0] == "/opt/qgis/python3"
    assert found.count(sys.executable) == 1


def test_probe_missing_interpreter() -> None:
    result = probe("/nonexistent/python3")
    assert not result.ok
    assert "could not run" in result.problems[0]


def test_probe_interpreter_without_qgis(tmp_path: pytest.TempPathFactory) -> None:
    if os.name == "nt":
        fake = tmp_path / "python.cmd"  # type: ignore[operator]
        fake.write_text("@echo boom 1>&2\r\n@exit /b 1\r\n")
    else:
        fake = tmp_path / "python"  # type: ignore[operator]
        fake.write_text("#!/bin/sh\necho 'boom' >&2\nexit 1\n")
        fake.chmod(0o755)
    result = probe(str(fake))
    assert not result.ok
    assert "probe failed" in result.problems[0]


def test_explicit_bad_choice_is_not_replaced() -> None:
    python, probes = find_qgis_python("/nonexistent/python3")
    assert python is None
    assert len(probes) == 1


def test_doctor_reports_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["doctor", "--qgis-python", "/nonexistent/python3"]) == 1
    assert "No usable QGIS Python" in capsys.readouterr().out


@pytest.mark.qgis
def test_doctor_success(capsys: pytest.CaptureFixture[str]) -> None:
    if not probe(sys.executable).ok:
        pytest.skip("no PyQGIS + mcp-for-qgis-host here")
    assert main(["doctor", "--qgis-python", sys.executable]) == 0
    out = capsys.readouterr().out
    assert "host started" in out and "tools" in out


def test_doctor_prints_checks_and_fails_on_failure(capsys: Any) -> None:
    from mcp_for_qgis.cli import _print_diagnosis

    healthy = {
        "is_error": False,
        "data": {
            "ok": True,
            "versions": {"qgis": "3.44", "gdal": "3.4"},
            "providers": {"native": 321},
            "checks": [{"name": "PROJ", "status": "ok", "detail": "fine", "fix": ""}],
        },
    }
    assert _print_diagnosis(healthy) == 0
    out = capsys.readouterr().out
    assert "qgis 3.44" in out and "native 321" in out and "[OK  ] PROJ: fine" in out
    broken = {
        "is_error": False,
        "data": {
            "ok": False,
            "versions": {},
            "providers": {},
            "checks": [{"name": "NumPy", "status": "fail", "detail": "ABI", "fix": "reinstall"}],
        },
    }
    assert _print_diagnosis(broken) == 1
    out = capsys.readouterr().out
    assert "[FAIL] NumPy: ABI" in out and "fix: reinstall" in out and "none" in out
    assert _print_diagnosis({"is_error": True, "error": {"message": "boom"}}) == 1
