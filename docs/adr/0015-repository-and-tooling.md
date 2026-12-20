# ADR-0015: Repository layout and engineering tooling

- **Status:** Accepted
- **Date:** 2026-12-10

## Decision

- **Monorepo, uv workspace** with three distributions under `packages/` (ADR-0011). A single
  `uv.lock` pins everything. The dev venv is created on QGIS's own Python with
  `--system-site-packages`, so PyQGIS is importable, and `PYTHONNOUSERSITE=1` is set (a
  pip-installed PyQt5 in `~/.local` breaks `import qgis.core`).
- **Quality gates** (pre-commit locally, the same commands in CI):
  - `ruff` lint (pycodestyle, pyflakes, isort, bugbear, pyupgrade, bandit, pydocstyle with
    Google convention, pylint subset) and `ruff format`;
  - `mypy --strict` on all three packages (PyQGIS calls are untyped; everything else is typed);
  - the import-boundary check, SPDX check and dependency-licence check (ADR-0011);
  - `pytest` with markers: unit tests run anywhere, `@pytest.mark.qgis` tests need PyQGIS;
  - coverage ≥ 85 % for `mcp_for_qgis_protocol` and `mcp-for-qgis` in the no-QGIS job. The QGIS matrix
    reports coverage for all packages.
- **CI (GitHub Actions):** a no-QGIS job on Python 3.10 and 3.12; a QGIS integration matrix in
  `qgis/qgis` containers (3.40, 3.44, latest); a sign-off job on pull requests.
- **Commits:** Conventional Commits with a DCO sign-off, checked by a commit-msg hook and in CI.
  **Releases:** release-please (manifest mode, one component per package) writes changelogs and
  version bumps. Nothing is published automatically.
- **Dependencies:** Dependabot (uv + GitHub Actions), grouped dev-tool updates.
- **Docs:** ADRs in `docs/adr/`, the design doc in `docs/design.md`, research in
  `docs/research/`. A docs site is planned (Phase 15).

## Alternatives considered

- **Poetry or pip-tools:** slower, and their workspace support is weaker than uv's.
- **import-linter** for the boundary rules: it cannot express "stdlib only" allowlists or
  licence intent, so we use a 60-line AST script instead (`scripts/ci/check_boundaries.py`).
- **pyright:** good, but mypy's strict mode is more established in the QGIS plugin ecosystem.
  We may revisit.

## Consequences

- One command (`scripts/dev/setup.sh`) sets up a working environment on a machine with QGIS.
- Private-repository CI minutes are limited. The QGIS matrix runs after the cheap checks pass.
- Branch protection on a private repository needs a paid GitHub plan (owner action).
