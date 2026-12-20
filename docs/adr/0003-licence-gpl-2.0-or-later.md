# ADR-0003: Licence: GPL-2.0-or-later

- **Status:** Superseded by [ADR-0011](0011-licensing-open-core.md)
- **Date:** 2026-12-10

## Context

- The repository started with an Apache-2.0 `LICENSE` and no code.
- QGIS and PyQGIS are licensed GPL-2.0-or-later. Plugins published on plugins.qgis.org must
  use a GPLv2-or-later-compatible licence.
- Apache-2.0 is compatible with GPLv3 but **not** with GPLv2. Code that imports PyQGIS is
  generally treated as a derivative work of QGIS.
- MCP for QGIS's core and toolsets run *inside* QGIS (live mode) and import PyQGIS everywhere.
- No outside contributions have been accepted yet, so the licence can change freely now.
  After contributions arrive, changing it needs every contributor's agreement.

## Decision

License the whole project under **GPL-2.0-or-later**, the same as QGIS:

- `LICENSE` holds the GPLv2 text; SPDX identifier `GPL-2.0-or-later` in `pyproject.toml`,
  plugin `metadata.txt` and source headers (`# SPDX-License-Identifier: GPL-2.0-or-later`).
- Contributions are accepted under the same licence with a DCO sign-off
  (`Signed-off-by:`), not a CLA.
- Third-party dependencies must be GPL-compatible. Permissive licences (MIT, BSD) are fine
  anywhere. Apache-2.0 dependencies (GPLv3-compatible, which our "or later" clause allows) are
  used only in the server package, installed separately by pip, and never bundled into the
  plugin. The plugin has no third-party dependencies at all (ADR-0005). A dependency licence
  check runs in CI.

## Alternatives considered

- **Keep Apache-2.0:** not GPLv2-compatible, so the plugin can't be listed on plugins.qgis.org,
  and the licensing is questionable for code that imports PyQGIS.
- **Split licensing (Apache server + GPL plugin):** the server's headless backend imports
  PyQGIS as well, so the split buys little and confuses contributors.
- **GPL-3.0-or-later:** also fine legally, but GPL-2.0-or-later matches QGIS exactly, so code can
  move between MCP for QGIS and QGIS core in both directions.

## Consequences

- One licence to explain; matches the QGIS ecosystem.
- Commercial users can use MCP for QGIS freely. Distributing modified versions requires sharing source.
- The README and docs state the licence clearly.
