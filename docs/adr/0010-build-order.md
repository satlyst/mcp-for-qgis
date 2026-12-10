# ADR-0010: Build order: headless first

- **Status:** Superseded by [ADR-0016](0016-build-order-v2.md)
- **Date:** 2026-12-10

## Context

There are two runtimes (ADR-0005) and many feature areas. We want something useful early,
fast test cycles, and to avoid building the GUI before the core API has settled.

## Decision

Build in this order (milestones in the design doc §7):

1. **M1, headless core (v0.1.0 alpha):** repository and CI setup → core registry and schema
   generation → headless runtime and executor → MCP server (stdio) with tool search →
   project/layers/io/crs toolsets → generated Processing toolset → map rendering as images.
2. **M2, live (v0.2.0):** bridge protocol → QGIS plugin shell, dock and approvals → undo
   and AI-changes log → Streamable HTTP → long-running jobs.
3. **M3, domain (v0.3.0):** skills framework → validation layer → styling and layouts →
   hydrology, geology and remote-sensing skills.
4. **M4, v1.0.0:** API freeze, docs and tutorials, packaging (PyPI, plugin repository, Docker),
   cross-platform hardening, security review.

## Alternatives considered

- **Live plugin first** (what most existing projects do): quicker to demo, but it ties the core
  to GUI concerns, makes CI harder (needs a display), and puts us directly against about ten
  existing plugins before we have anything that sets us apart.

## Consequences

- Headless CI tests are fast and reliable from day one, and M1 is already useful for batch and
  agent workflows.
- Live mode builds on a tested core, so its work is mostly bridge, UI and UX.
- Early demos are terminal- and image-based rather than "watch QGIS move", which is acceptable.
