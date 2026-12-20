# ADR-0002: Supported QGIS and Python versions

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

- QGIS 3.44 is the current long-term release (LTR) and the last 3.x line. On Ubuntu 22.04 the
  official qgis.org repository tops out at 3.44.16 (checked 2026-12-10). QGIS 4.x (Qt6) is
  built only for newer platforms.
- Many organisations lag one LTR behind, so 3.40 is still widespread.
- QGIS bundles its own Python: 3.10 on Ubuntu 22.04 system packages, newer on OSGeo4W
  (Windows), macOS and recent distributions.
- The local development machine runs QGIS 3.44.16 (upgraded from distro 3.22.4 on
  2026-12-10 with `scripts/dev/install-qgis-ubuntu.sh`): 729 Processing algorithms headless,
  Qt 5.15.3, GDAL 3.4.1, Python 3.10.12.

## Decision

- **QGIS:** support **3.40 and newer, including 4.x**. CI matrix: 3.40, 3.44 (LTR), latest 4.x.
  Development baseline: 3.44 LTR.
- **Python:** **3.10 and newer** for all packages.
- **Qt:** import Qt only through `qgis.PyQt` and use fully scoped enums
  (`Qt.AlignmentFlag.AlignLeft`), so the same code runs on Qt5 (QGIS 3) and Qt6 (QGIS 4).
- **Environment:** the headless server runs in a virtualenv created with
  `--system-site-packages` on top of the QGIS Python, so PyQGIS is visible and our dependencies
  stay isolated. The launcher sets `PYTHONNOUSERSITE=1`, because pip packages in `~/.local`
  (e.g. a pip-installed PyQt5) can shadow the system PyQt and break `import qgis.core`. This
  was observed on the development machine.

## Alternatives considered

- **3.28+ (as nkarasiak/qgis-mcp does):** a wider audience, but older APIs and more CI cost for
  LTRs that are out of support.
- **3.44+ only:** simpler, but excludes 3.40 users for little gain; the API differences are small.
- **QGIS 4 only:** too early; most users are on 3.x.

## Consequences

- Version-specific code paths are rare and isolated in `mcp_for_qgis.runtime.compat`.
- Python 3.11+ syntax is not allowed (e.g. no `except*`, no `typing.Self`); ruff's
  `target-version = "py310"` enforces this.
- Dropping a QGIS version is a minor-version change, announced in the changelog.
