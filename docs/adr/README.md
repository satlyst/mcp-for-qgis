# Architecture decision records

Significant decisions are recorded here as short ADRs ([MADR](https://adr.github.io/madr/) style).
An ADR is immutable once accepted. To change a decision, add a new ADR that supersedes it.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-supported-qgis-and-python-versions.md) | Supported QGIS and Python versions | Accepted |
| [0003](0003-licence-gpl-2.0-or-later.md) | Licence: GPL-2.0-or-later | Superseded by 0011 |
| [0004](0004-project-name.md) | Project name: MCP for QGIS | Accepted |
| [0005](0005-process-architecture.md) | Process architecture: one server, headless and live backends | Superseded by 0012 |
| [0006](0006-mcp-sdk.md) | MCP SDK: official `mcp` Python SDK | Accepted |
| [0007](0007-progressive-disclosure.md) | Progressive disclosure (tool search) as the default MCP surface | Accepted |
| [0008](0008-safety-model.md) | Safety model | Accepted |
| [0009](0009-threading-and-long-running-jobs.md) | Threading and long-running jobs | Accepted, amended by 0012 |
| [0010](0010-build-order.md) | Build order: headless first | Superseded by 0016 |
| [0011](0011-licensing-open-core.md) | Licensing: open core (proprietary server, GPL host, MIT protocol) | Superseded by 0031 |
| [0012](0012-process-architecture-v2.md) | Process architecture v2: QGIS always runs in host processes | Accepted |
| [0013](0013-results-contract.md) | Results contract: units, warnings, completeness | Accepted |
| [0014](0014-clean-room-build.md) | Build from scratch (clean-room policy) | Accepted |
| [0015](0015-repository-and-tooling.md) | Repository layout and engineering tooling | Accepted |
| [0016](0016-build-order-v2.md) | Build order v2: correctness and robustness before breadth | Accepted |
| [0017](0017-job-engine.md) | Job engine: plan on the interactive host, run on killable workers | Accepted |
| [0018](0018-hydrology-provider.md) | Hydrology as an MCP for QGIS Processing provider built on one D8 flow model | Accepted |
| [0019](0019-database-toolset.md) | A database toolset on QGIS's connection API, with guards enforced by the database | Accepted |
| [0020](0020-web-services-display-vs-measurement.md) | Web services: display layers vs native-grid downloads | Accepted |
| [0021](0021-stac-physical-values.md) | STAC search and load with per-catalogue physical values | Accepted |
| [0022](0022-mesh-point-cloud-virtual-layers.md) | Mesh, point cloud and virtual layers | Accepted |
| [0023](0023-attributes-and-expressions.md) | Attributes and expressions | Accepted |
| [0024](0024-layout-atlas-themes-3d.md) | Layout polish, atlas, bookmarks, map themes and 3D views | Accepted |
| [0025](0025-transports-resources-prompts-install.md) | Streamable HTTP, resources, prompts, skills and client setup | Accepted |
| [0026](0026-editing-journal-safety.md) | Feature editing, the changes journal, permission modes and policy | Accepted |
| [0027](0027-desktop-live-mode.md) | QGIS Desktop live mode | Accepted |
| [0028](0028-processing-models.md) | Processing models: a checked spec in, a Model Designer file out | Accepted |
| [0029](0029-typed-references.md) | Typed references | Accepted |
| [0030](0030-windows-support.md) | Windows support | Accepted |
| [0031](0031-open-source-gpl.md) | Open source: GPL-2.0-or-later server and host, MIT protocol | Accepted |
| [0032](0032-pypi-release-bundled-host.md) | PyPI release with the host bundled in the server wheel | Accepted |

Template: copy [`template.md`](template.md).
