# ADR-0009: Threading and long-running jobs

- **Status:** Accepted; amended by [ADR-0012](0012-process-architecture-v2.md) (long jobs move to worker hosts)
- **Date:** 2026-12-10

## Context

- Most QGIS APIs (`QgsProject`, layers, canvas, layouts) must be used from the Qt main thread.
- GIS operations can take seconds to hours (raster terrain analysis, large overlays, GRASS
  modules).
- MCP clients time out long requests. Claude Code, for example, gives up after about 120 s unless
  progress notifications keep the request alive. Users need to be able to cancel.
- Epic's Unreal 5.8 MCP runs everything on the main thread (good) but has no timeouts, sends
  only a counter as progress, and never passes cancellation through to the running tool (bad).

## Decision

1. **Main-thread execution.** All tool code runs on the Qt main thread through an
   `Executor` interface in `orogen.core`:
   - headless: the MCP transport runs an asyncio loop in a worker thread and posts calls to the
     Qt main thread (queued signal), getting results back as futures;
   - live: the bridge server lives on the Qt event loop, so calls already arrive on the main
     thread.
   Calling the executor's blocking API *from* the main thread raises immediately instead of
   deadlocking.
2. **One call at a time per project** for state-changing tools (a simple main-thread queue).
   Read-only tools may run while a background job is in progress.
3. **Background work.** Tools that may take more than about 1 s (Processing, renders, exports,
   statistics on large layers) run as `QgsTask` with `QgsProcessingFeedback`:
   - `progressChanged` → MCP `notifications/progress` with real `progress`/`total` and a message;
   - MCP `notifications/cancelled` (or bridge `cancel`) → `feedback.cancel()` / `task.cancel()`;
   - Processing log output is collected and returned with the result (trimmed).
4. **Timeouts.** Every tool has a default timeout (configurable per tool and per call). When it
   expires, the work is cancelled and an error result explains what happened.
5. **Job handles.** If a job is still running close to the client's request timeout (default
   budget 90 s), the call returns `{job_id, status: "running", progress}` and the agent
   continues with `jobs.status(job_id)`, `jobs.result(job_id)` and `jobs.cancel(job_id)`. Long
   GRASS or terrain runs therefore never hit client timeouts.
6. **Per-call context** (`contextvars`): call id, progress reporter, cancellation token,
   collected warnings. No global listeners.

## Alternatives considered

- **Run tools on worker threads:** unsafe for most QGIS APIs, and would cause crashes that are
  hard to reproduce.
- **Rely on client progress heartbeats only:** clients differ, and some don't send progress
  tokens. Job handles always work.

## Consequences

- Toolsets must be written against the `Executor`/`QgsTask` helpers, not raw threads. Reviews
  enforce this.
- The main-thread queue keeps behaviour deterministic, at the cost of no parallel writes, which
  is acceptable for a desktop GIS.
- Integration tests must cover cancellation, timeouts and job handles explicitly.
