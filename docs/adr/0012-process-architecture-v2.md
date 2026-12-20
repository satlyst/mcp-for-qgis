# ADR-0012: Process architecture v2: QGIS always runs in host processes

- **Status:** Accepted
- **Date:** 2026-12-10
- **Supersedes:** [ADR-0005](0005-process-architecture.md). **Amends:** [ADR-0009](0009-threading-and-long-running-jobs.md)

## Context

ADR-0005 ran QGIS **inside** the server process in headless mode. Three things changed:

1. **Licensing (ADR-0011):** the proprietary server must not import PyQGIS.
2. **Stress benchmark (2026-12-10, 67 findings):** long batches and SQL on the QGIS main thread
   froze everything, even `ping` (L-03, L-33, L-57). An out-of-memory crash ended the session
   (T03). A client timeout lost every per-item result of a batch (L-57).
3. **Epic's Unreal MCP**, our architectural model, keeps the tool registry separate from the
   transport and executes tools strictly on the main thread. We keep both ideas, but put the
   transport and the "brain" in a separate process from the engine.

## Decision

```
MCP client ──stdio / HTTP──► mcp-for-qgis server (proprietary, no QGIS)
                               ├─ catalogue, tool search, validation, jobs, data access
                               └─ HostClient ──MCP for QGIS Host Protocol (JSON-RPC/NDJSON)──┐
                                                                                             ▼
                         ┌─────────────── one or more QGIS hosts (GPL) ──────────────────────┐
                         │ headless worker: python -m mcp_for_qgis_host.headless (stdio)     │
                         │ desktop plugin:  QGIS Desktop, local socket + token               │
                         │ registry ─► toolsets ─► PyQGIS (main thread)                      │
                         └───────────────────────────────────────────────────────────────────┘
```

- **Hosts own QGIS.** Each host process holds its own `ToolRegistry` (Epic-style: toolsets
  register explicitly, schemas come from code) and runs tools on its Qt main thread.
- **Protocol:** JSON-RPC 2.0, one JSON message per line. Methods: `host.hello` (version
  negotiation, token for sockets), `host.ping`, `host.shutdown`, `tools.list`, `tools.call`.
  Host→server notifications: `progress` (later also `log` and `tools.changed`). The host
  validates arguments against its own schemas, so there is one source of truth.
- **stdout hygiene:** the headless host moves fd 1 to stderr at startup and writes protocol frames
  only to a private duplicate of the original stdout. GDAL, Qt or GRASS output can't corrupt
  the stream.
- **Crash isolation:** if a host dies, the server fails the pending calls with a clear error,
  restarts the host on the next call, and adds a `host_restarted` warning (severity `critical`)
  telling the agent that the project state is gone.
- **Worker pool (planned, Phase 10):** long jobs (Processing, batches, raster stacks) are
  dispatched to **separate headless worker hosts**, each with its own main thread. The
  interactive host stays responsive, a runaway job can be killed without losing the session,
  and batches run in parallel with per-item status. Results are files plus summaries.
- **Live mode (Phase 9):** the Desktop plugin serves the same protocol on a local socket. The
  server can talk to the live host for interactive work and still use headless workers for heavy
  jobs.

## Alternatives considered

- **QGIS inside the server (ADR-0005):** one process fewer, but it violates ADR-0011, a QGIS crash
  kills the session, and there is no parallelism.
- **Threads inside one QGIS process for long jobs (`QgsTask` only):** still useful inside a host,
  but QGIS objects are not thread-safe, and a hung GDAL call cannot be killed without killing
  the process. Separate processes can be.

## Consequences

- Headless and live hosts share 100 % of the tool code. Only bootstrap and transport differ.
- Each extra process costs memory (~150–300 MB per QGIS host), so the worker pool needs a size
  limit and idle shutdown.
- Project state lives in a host. Workers receive explicit inputs (paths, layer sources) rather
  than shared project state, which also makes runs reproducible (provenance, Phase 12).
- Measured on the dev machine: host start 0.5 s, `doctor` round trip under 1 s.
