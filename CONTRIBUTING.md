# Contributing to MCP for QGIS

## Before you start

- MCP for QGIS is **open-source software**: GPL-2.0-or-later, with the protocol package under MIT
  ([ADR-0031](docs/adr/0031-open-source-gpl.md)). Your contribution is licensed under the licence
  of the package it changes. Sign off every commit (`git commit -s`) to state, under the
  [Developer Certificate of Origin](https://developercertificate.org/), that you have the right
  to contribute it.
- **Write everything from scratch.** Do not copy code from other MCP servers (most are GPL) or
  from Epic's Unreal Engine sources (EULA). Reading them for ideas is fine; copying is not.

## Setup

```bash
scripts/dev/setup.sh
uv run pre-commit install --hook-type pre-commit --hook-type commit-msg
```

You need QGIS 3.40+ installed (its Python provides PyQGIS). On Ubuntu see
`scripts/dev/install-qgis-ubuntu.sh`; or use the Docker image in `docker/`.

On Windows install QGIS with the standalone installer, OSGeo4W or
`scripts\dev\install-qgis-windows.ps1` (elevated), then run
`powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1` instead of `setup.sh` (run
it again after a QGIS upgrade; `-QgisRoot` chooses between installs). The commands below are
the same: the venv starts every Python with QGIS's environment
([ADR-0030](docs/adr/0030-windows-support.md)). Tests that need POSIX file modes, or symbolic
links without Developer Mode, skip those parts.

## Everyday commands

| Task | Command |
|---|---|
| All tests | `uv run pytest` |
| Unit tests only (no QGIS) | `uv run pytest -m "not qgis"` |
| Lint + format | `uv run ruff check --fix . && uv run ruff format .` |
| Types | `uv run mypy packages/mcp-for-qgis-protocol/src packages/mcp-for-qgis/src packages/mcp-for-qgis-host/src` |
| Licence boundary | `uv run python scripts/ci/check_boundaries.py` |
| Check QGIS setup | `uv run mcp-for-qgis doctor` |

## Rules the CI enforces

1. **Licence boundary.** `packages/mcp-for-qgis` never imports `qgis`, Qt, `osgeo` or `mcp_for_qgis_host`.
   `mcp_for_qgis_protocol` imports only the standard library. `mcp_for_qgis_host` imports only the standard
   library, QGIS and `mcp_for_qgis_protocol`.
2. **No copyleft dependencies** in the server (`scripts/ci/check_licenses.py`).
3. **SPDX header** for the package's licence at the top of every Python file.
4. **Strict typing** (`mypy --strict`), ruff lint and format.
5. **Coverage** of at least 85 % for the protocol and server packages.
6. **Conventional Commits** with a DCO sign-off: `feat(layers): add point clouds` + `git commit -s`.

## Writing a tool

- Put it in a `Toolset` in `packages/mcp-for-qgis-host/src/mcp_for_qgis_host/toolsets/`, typed, with a
  Google-style docstring (the schema and description are generated from both).
- Set `read_only` / `destructive` / `idempotent` / `open_world` honestly.
- **Check inputs before changing anything** (paths, CRS, overwrite).
- **State units** in results and **attach warnings** for known traps (`ToolResult.warn`). Use
  `critical` when the result is probably wrong.
- Add unit tests and a QGIS integration test with a small synthetic dataset.

## Releases

Release notes and version bumps come from Conventional Commits via release-please. Versions follow
SemVer; the tool API is unstable before 1.0.
