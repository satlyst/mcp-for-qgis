# ADR-0031: Open source: GPL-2.0-or-later server and host, MIT protocol

- **Status:** Accepted
- **Date:** 2026-12-20
- **Supersedes:** [ADR-0011](0011-licensing-open-core.md)

## Context

- ADR-0011 kept the server proprietary so that Satlyst could sell it, and licensed only the
  QGIS host (GPL-2.0-or-later) and the protocol (MIT) as open source.
- Satlyst has decided to publish MCP for QGIS as open source instead, to reach QGIS users.
- QGIS is GPL-2.0-or-later, and QGIS users and plugin authors know that licence.

## Decision

1. The server package `mcp-for-qgis`, the scripts, the tests, the CI configuration and the
   documentation are licensed **GPL-2.0-or-later**, like the host package.
2. The protocol package `mcp-for-qgis-protocol` stays **MIT**, so that other tools can implement
   the host protocol without licence questions.
3. Contributions are accepted under the licence of the package they change, with a Developer
   Certificate of Origin sign-off on every commit. No contributor licence agreement is required.
4. The process boundary of ADR-0012 stays: the server never imports QGIS, Qt or the host
   package. It is now an architecture rule (isolation, crash safety), not a licence rule, and
   CI still enforces it.
5. The server keeps permissive dependencies only (`scripts/ci/check_licenses.py`), which keeps
   everything compatible with GPL version 2.

## Alternatives considered

- MIT or Apache-2.0 for the server: allows closed forks of the part that carries most of the
  work. Apache-2.0 is also not compatible with GPL version 2.
- Keep the server proprietary in a public repository: the source would be readable but not open
  source, which does not fit the goal.

## Consequences

- Anyone can use, study, change and share MCP for QGIS. Distributed modified versions must stay
  GPL.
- Without a contributor licence agreement, Satlyst cannot later relicense outside contributions
  under other terms without the contributors' consent.
- Commercial packaging items from ADR-0011 and ADR-0016 (EULA, licence keys) no longer apply.
- Older ADRs and the changelog still describe the server as proprietary where they record the
  history; this ADR is the current rule.
