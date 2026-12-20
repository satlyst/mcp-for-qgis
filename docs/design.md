# MCP for QGIS: design document

> **MCP for QGIS** is a commercial [Model Context Protocol](https://modelcontextprotocol.io/) (MCP)
> server with open-source QGIS parts that lets AI agents drive [QGIS](https://qgis.org/): load data, run analysis, style
> layers, produce maps, and carry out whole GIS workflows, in a headless (batch/server) runtime
> or live inside QGIS Desktop.

| | |
|---|---|
| Status | Draft v0.2 (Phase 1 done; first vertical slice built) |
| Last updated | 2026-12-10 |
| Decisions | [`docs/adr/`](adr/) |
| Licence | Open core: proprietary server, GPL-2.0-or-later QGIS host, MIT protocol ([ADR-0011](adr/0011-licensing-open-core.md)) |
| Evidence | [Benchmark 01](research/benchmark-01-nkarasiak-qgis-mcp.md), [stress benchmark (67 findings)](research/qgis-mcp-limitations-log.md) |

---

## 1. Problem

GIS work in QGIS is powerful but manual: an engineer clicks through dialogs, chains Processing
algorithms, checks CRSs, styles layers and builds print layouts by hand. AI agents such as Claude
Code can plan and carry out such work, but only if they can **see** the project (layers, CRS,
extents, attributes, rendered map) and **act** on it through a safe, well-described tool
interface. MCP is the standard way to give an agent that interface.

## 2. Goals

1. **Cover the full workflow.** An agent can complete realistic GIS tasks from start to finish:
   data loading → preparation → analysis → validation → cartography → export.
2. **All of QGIS Processing** (729 algorithms on a stock QGIS 3.44 install: native, GDAL, GRASS,
   …) is reachable without hand-writing a tool per algorithm.
3. **Two runtimes, one tool layer.** The same tools run **headless** (no GUI; CI, servers,
   batch) and **live** in QGIS Desktop, where the user watches and approves changes.
4. **The agent can check its own work.** Rendered maps come back as real images, and outputs carry
   summaries (counts, extents, statistics) plus automatic sanity checks (CRS, units, DEM quality).
5. **Safe by default.** Read-only and destructive tools are marked; destructive actions need
   approval, are undoable, and never overwrite source data silently. Arbitrary code execution
   is off unless explicitly enabled.
6. **Domain workflows** for hydrology, geology/terrain and earth sciences, packaged as
   *skills* that guide the agent.
7. **Production quality.** Typed, tested against several QGIS versions, documented, packaged
   (licensed server distribution + QGIS plugin repository for the GPL host), semver releases.
8. **Correct or loud.** No silently wrong results: every result states units and carries
   warnings with a severity and a completeness flag ([ADR-0013](adr/0013-results-contract.md)).
   This goal comes straight from the stress benchmark, where silent wrong answers were the
   dominant failure.
9. **Commercially sellable.** The value-carrying server is proprietary, and the boundary to GPL
   code is enforced in CI ([ADR-0011](adr/0011-licensing-open-core.md)). Everything is built
   from scratch ([ADR-0014](adr/0014-clean-room-build.md)).

## 3. Non-goals (for now)

- Building our own chat UI or LLM integration. MCP for QGIS is the tool layer; the agent is any
  MCP client (Claude Code, Claude Desktop, Cursor, VS Code, Codex, Gemini CLI, …). An in-QGIS
  chat dock is in the backlog.
- Replacing GIS judgement. MCP for QGIS surfaces warnings and evidence; the user stays responsible
  for scientific validity.
- Hosting data or offering a cloud service.
- QGIS < 3.40 ([ADR-0002](adr/0002-supported-qgis-and-python-versions.md)).

## 4. Landscape and differentiation

The space is crowded. As of 2026-12-10 the QGIS plugin repository lists about 38 AI/agent
plugins, including several MCP bridges ("QGIS MCP", "QGIS Agent MCP", "WAI QGIS MCP", "QGIS
Salah MCP", "QGIS Copilot", …) and in-QGIS chat assistants ("QGIS Agent", "AgenticGIS", "AI
Copilot", …). The most complete open-source MCP is
[nkarasiak/qgis-mcp](https://github.com/nkarasiak/qgis-mcp) (126 hand-written tools, GPL-2.0,
QGIS ≥ 3.28, live mode only).

What MCP for QGIS does differently:

| Area | Typical existing plugin | MCP for QGIS |
|---|---|---|
| Runtime | Live QGIS only (socket inside the GUI) | **Headless and live**, one tool layer |
| Processing | One generic `execute_processing` tool, or none | **Generated from the Processing registry**: searchable, typed schemas for every algorithm |
| Tool surface | Tens to 100+ tools listed up front | **Progressive disclosure** (tool search): small fixed surface, schemas fetched on demand |
| Visual feedback | Screenshot as base64 text, or none | **MCP image content**: the agent can see its maps |
| Safety | Usually none; "execute code" on by default | Read/write markings, approval modes, undo per agent turn, file sandbox, code execution off by default |
| Long jobs | Blocking calls; client timeouts | Background `QgsTask`, real progress, cancellation, job handles |
| Domain | Generic | Hydrology / geology / earth-science **skills** + scientific sanity checks |
| Engineering | Varies | CI across QGIS versions, contract tests, agent eval suite, docs |

Prior art studied: Epic's built-in Unreal Engine MCP (UE 5.8). We adopt its architectural
*shape* (registry separate from transport, schemas generated from code, tool search, errors as
data, strict main-thread execution) and fix its observed weaknesses (images sent as text, no
access markings or undo, no auth, no timeouts or cancellation). **No Epic code is used**; the
study notes are kept out of this repository.

## 5. Architecture

### 5.1 Overview

The server never imports QGIS. QGIS always runs in **host processes** that speak the MCP for QGIS
Host Protocol ([ADR-0012](adr/0012-process-architecture-v2.md)):

```
 MCP client (Claude Code, …)
      │ stdio (default)  |  Streamable HTTP + bearer token (M2)
      ▼
┌───────────── mcp-for-qgis server process (proprietary, no QGIS) ───────────────┐
│  mcp_server   MCP adapter (official `mcp` SDK, low-level API): meta-tools,     │
│               progressive/eager listing, results with warnings first           │
│  app/catalog  catalogue, name resolution, tool search                          │
│  hosts        HostClient: spawn/handshake/multiplex/restart host processes     │
│  (planned)    validation post-conditions · job engine + worker pool ·          │
│               data access (STAC, signed URLs) · skills · provenance · licensing│
└───────────────┬────────────────────────────────────────────────────────────────┘
                │ MCP for QGIS Host Protocol: JSON-RPC 2.0, one JSON message per line (MIT spec)
      ┌─────────┴───────────────────────────┬──────────────────────────────────┐
      ▼                                     ▼                                  ▼
 headless host (stdio)               worker hosts (planned)           QGIS Desktop plugin
 python -m                           long jobs, batches, in           (Phase 9; local socket
   mcp_for_qgis_host.headless        parallel, killable               + token, approvals UI)
 ToolRegistry ► toolsets ► PyQGIS
```

### 5.2 Packages and dependency rules

| Package | Licence | Role | Allowed imports |
|---|---|---|---|
| `mcp-for-qgis-protocol` (`mcp_for_qgis_protocol`) | MIT | Host protocol (JSON-RPC, framing, dispatcher) and tool SDK (`@tool`, `Toolset`, schema generation, validation, `ToolRegistry`, `ToolResult`) | **stdlib only** |
| `mcp-for-qgis-host` (`mcp_for_qgis_host`) | GPL-2.0-or-later | Toolsets on PyQGIS, headless host, Desktop plugin | stdlib + `qgis`/`processing`/`osgeo` + `mcp_for_qgis_protocol` |
| `mcp-for-qgis` | Proprietary | MCP server, catalogue, host management, validation, jobs, data access, skills, CLI (`mcp-for-qgis serve`, `mcp-for-qgis doctor`) | anything permissive; **never** `qgis`, Qt, `osgeo` or `mcp_for_qgis_host` |

The rules are enforced in CI by `scripts/ci/check_boundaries.py`, and the server's dependency
licences by `scripts/ci/check_licenses.py`. The QGIS plugin will vendor `mcp_for_qgis_protocol`, so it
installs from plugins.qgis.org with no pip step.

### 5.3 Tool model

- A **toolset** is a named group of tools with a version and description
  (e.g. `layers`, `processing`, `render`). The interface is
  `name, version, description, tools() → [ToolSpec], execute(tool, args, ctx) → Future[Result]`.
  Most toolsets are Python classes with decorated methods; `processing` is **generated** from
  `QgsApplication.processingRegistry()`.
- A **tool** is a typed Python function:

  ```python
  @tool(read_only=True)
  def layer_info(layer: LayerRef, include_stats: bool = False) -> LayerInfo:
      """Describe a layer: CRS, extent, geometry type, fields, feature count.

      Args:
          layer: The layer to describe.
          include_stats: Also compute per-field statistics (slower on large layers).
      """
  ```

  The decorator generates the JSON Schema from the signature and docstring (types, defaults →
  `required`/`default`, `Literal`/`Enum` → `enum`, `Annotated[..., Range(0, 1)]` →
  `minimum`/`maximum`, per-argument descriptions from `Args:`), the output schema from the return
  type, and MCP `annotations` from the decorator flags.
- **Typed references** replace bare strings: `LayerRef {id | name}`, `FeatureRef {layer, fid}`,
  `CrsRef {authid | wkt}`, `Extent {xmin, ymin, xmax, ymax, crs}`, `FieldRef`, `FileRef`. Each has a
  converter that resolves it against the current project and fails with a message the model can
  act on ("no layer named 'rivers'; layers are: …").
- **Results** follow one envelope ([ADR-0013](adr/0013-results-contract.md)):
  `{is_error, data, text, warnings[{code, severity, message, details}], complete}`. The MCP
  adapter puts warnings first in the text the model reads and returns the envelope as
  `structuredContent`. Images (→ MCP `image` content, downscaled) and files
  (→ `resource_link` / path) follow in Phase 7. Tools return `ToolResult[T]`, and `T` becomes
  the published output schema.
- **Errors are data:** argument and runtime errors return `isError` results that echo the
  offending arguments and list valid choices; tracebacks are trimmed. Each call has its own
  error context (`contextvars`).
- **Names** are short and stable: `<toolset>.<tool>` (`layers.add`). On MCP they appear as
  `layers_add`, because many clients (including the Anthropic API) reject dots. Every entry
  point accepts the qualified form, the MCP form, and the short form when unambiguous.

### 5.4 MCP surface (progressive disclosure)

By default the server lists a small fixed set of tools ([ADR-0007](adr/0007-progressive-disclosure.md)):

| Tool | Purpose |
|---|---|
| `list_toolsets` | One line per toolset |
| `search_tools(query)` | Keyword search across all tools and Processing algorithms |
| `describe_toolset(name)` / `describe_tool(name)` | Full schemas on demand |
| `call_tool(name, arguments)` | Validated dispatch |
| `list_skills` / `get_skill(name)` | Workflow guidance |
| A few high-frequency tools listed directly | `project.info`, `render.map`, … |

An **eager mode** lists every tool directly, for clients that prefer it. Server `instructions`
tell the agent how to start. Skills are also exposed as MCP prompts and resources
(`skill://<name>`), and project/layer metadata as resources.

### 5.5 Threading and long-running work

QGIS APIs belong to the Qt main thread. All tool code runs there
([ADR-0009](adr/0009-threading-and-long-running-jobs.md)):

- **Server:** asyncio. The server holds no QGIS state. It multiplexes requests to hosts by id
  and never blocks on QGIS. A host crash fails only that host's pending calls
  ([ADR-0012](adr/0012-process-architecture-v2.md)).
- **Headless host:** single-threaded; it reads a request, runs the tool on its main thread and
  writes the result. (A `QSocketNotifier`-driven loop that lets `QgsTask`s progress between
  requests comes with the job engine.)
- **Live:** the bridge server is a `QTcpServer`/`QLocalServer` on the Qt event loop, so requests
  already arrive on the main thread.
- **Heavy work** (Processing, rendering, exports) runs as `QgsTask` with
  `QgsProcessingFeedback`: real percent/message progress → MCP `notifications/progress`; MCP
  cancellation → `feedback.cancel()`. Every tool has a timeout. Jobs that may outlive a client's
  request timeout return a **job handle** (`jobs.status`, `jobs.result`, `jobs.cancel`).
- **Long jobs and batches** go to separate **worker hosts** (planned). The interactive host stays
  responsive, runaway jobs can be killed, and batches report per-item status and can be resumed.
  This fixes benchmark findings L-03, L-33, L-41, L-45, L-52 and L-57.

### 5.6 Safety model

See [ADR-0008](adr/0008-safety-model.md). In short:

- Every tool declares `read_only` / `destructive` / `idempotent` / `open_world` → MCP annotations.
- **Permission modes:** `read-only`, `ask` (default in live mode: destructive calls show an
  approval dialog), `allow` (default headless, scoped by the sandbox).
- **Undo:** each agent turn / destructive call is one undo step; failures roll back; an
  "AI changes" log lets the user review and revert.
- **Never overwrite inputs silently:** outputs go to new files by default; overwriting needs an
  explicit flag and passes the permission check.
- **File sandbox:** reads and writes are confined to the project folder plus user-approved roots.
- **Arbitrary code** (`python.execute`) is off by default, opt-in per session, time-limited.
- **Untrusted content:** layer attributes, metadata and file contents are data, never
  instructions. Tool output marks them as such.
- **Transport:** stdio by default. HTTP binds to loopback only, with a per-launch bearer token and
  Origin/Host checks. The bridge uses a per-launch token stored in a user-only file.

### 5.7 Validation layer

After analysis tools run, cheap checks attach **warnings** to the result: geographic CRS used for
distance/area, mismatched layer CRSs, empty or tiny outputs, invalid geometries, DEM nodata/sinks,
implausible value ranges, unit mismatches. This is where MCP for QGIS helps with the judgement gap
instead of hiding it.

Already in the first slice: CRS units, raster scale/offset and no-data are reported on every
layer description, with warnings `missing_crs` (critical), `geographic_crs`,
`non_metric_units`, `scaled_raster`, `no_nodata`, `unknown_feature_count` and `empty_layer`.
Next come post-conditions on analysis outputs (value-range plausibility, completeness against
the source count, freshness against stale layers); see ADR-0013 §7.

### 5.8 Skills

A skill is a `SKILL.md` file (front matter: `name`, `description`, `toolsets`, `version`) plus an
optional Python `generate_prompt(project)` hook that injects live state (current layers, CRS,
available providers). Bundled skill families: data preparation, vector analysis, cartography,
hydrology (DEM conditioning → flow → streams → watersheds → flood/HAND), geology/terrain
(derivatives, lineaments, profiles), remote sensing (indices, classification, change). Users
can add their own skills directory.

## 6. Repository layout

```
packages/
  mcp-for-qgis-protocol/  src/mcp_for_qgis_protocol/  jsonrpc, framing, dispatcher, schema, validation,
                                                      tooling, registry            tests/   (MIT)
  mcp-for-qgis-host/      src/mcp_for_qgis_host/      runtime, headless, describe, paths,
                                                      toolsets/{project,layers}    tests/   (GPL)
                          qgis_plugin/                Desktop plugin (Phase 9)
  mcp-for-qgis/           src/mcp_for_qgis/           cli, app, catalog, hosts, mcp_server, results,
                                                      discovery                    tests/   (proprietary)
docs/               design doc, ADRs, research (benchmarks)
scripts/ci/         check_boundaries, check_spdx, check_licenses, check_commit_msg
scripts/dev/        setup.sh, setup.ps1 (Windows), install-qgis-ubuntu.sh, install-qgis-windows.ps1
docker/             Dockerfile.dev (qgis/qgis base)
skills/  examples/  tests/e2e/   (planned content)
```

## 7. Milestones

See [ADR-0016](adr/0016-build-order-v2.md) (it supersedes ADR-0010).

| Milestone | Release | Scope |
|---|---|---|
| **M1** | v0.1.0 alpha | Trustworthy headless core. Done: repository and CI, tool SDK + host protocol, headless host, MCP server with tool search, results contract. To do: CRS / data I/O / layer toolsets, generated Processing toolset, rendering as images, validation post-conditions, job engine v1 (worker hosts, job handles, progress, cancel), deep doctor |
| **M2** | v0.2.0 | Data access layer (STAC, signed URLs, cloud GDAL defaults, WFS paging, OGC capabilities), live QGIS plugin, approvals, undo / AI-changes log, Streamable HTTP |
| **M3** | v0.3.0 | Capability packs (point clouds, classification + accuracy, time series / phenology, SAR, siting / viewshed, network allocation), styling and layouts, domain skills, provenance and replay |
| **M4** | v1.0.0 | API freeze, docs, commercial packaging (EULA, licence keys, distribution), plugin listing, cross-platform support, security review |

## 8. Testing strategy

- **Unit** (plain pytest, no QGIS): registry, schema generation, validation, name resolution,
  MCP adapter with fake toolsets.
- **Contract:** every registered tool is callable with only its required arguments; generated
  schemas match runtime behaviour; golden schema files for the Processing toolset.
- **Integration:** real QGIS in Docker across the support matrix (3.40, 3.44, latest 4.x),
  with small open sample datasets (DEM, rivers, boundaries, geology).
- **End-to-end agent evals:** scripted GIS tasks run by an agent through the MCP server, scored
  on outcome (e.g. "delineate the watershed above this gauge and export a PDF map").
- **Cross-platform** smoke tests: Linux, Windows (OSGeo4W), macOS.

## 9. Open questions

- Exact JSON Schema mapping for complex Processing parameter types (matrix, multi-layer,
  TIN inputs, aggregates): settled while building Phase 6.
- Whether to also ship the MCP server inside the plugin (for users without Python tooling),
  e.g. via a bundled virtualenv bootstrapper. To be decided after M2 user feedback.
- QGIS 4 / Qt6 API differences that affect us beyond `qgis.PyQt` (enum scoping): to be tracked in CI.
- Telemetry: none planned; any future telemetry must be opt-in.
- Commercial model (per seat, per organisation, or usage based) and the licence-key mechanism:
  to be decided before M4. Needs legal review together with the EULA and CLA (ADR-0011).
- Worker-pool sizing and memory limits per host (ADR-0012): measured during job engine v1.
