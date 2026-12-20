# ADR-0009: Threading and long-running jobs

- **Status:** Accepted; amended by [ADR-0012](0012-process-architecture-v2.md) (long jobs move to worker hosts)
  and on 2026-12-12 (waits on the QGIS Desktop host, below)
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
   `Executor` interface in `mcp_for_qgis.core`:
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

## Amendment 2026-12-12: long calls on the QGIS Desktop host

An audit found that in QGIS Desktop every tool call ran to its end on the GUI thread, so the
window froze for as long as the call took. Decision 3 was not implemented for calls that run
in the user's QGIS. It is now, in `mcp_for_qgis_host.waiting`:

1. **Tool code stays on the GUI thread.** Only work that QGIS or Python can do elsewhere
   leaves it. The tool then waits in a nested event loop (`waiting.Wait`), so the window
   keeps painting and the user keeps working:

   | Work | Where it runs | Cancel |
   |---|---|---|
   | Processing run in the user's QGIS (in-memory inputs, `fields.spatial_join`) | `QgsProcessingAlgRunnerTask`, as the Processing toolbox does | feedback |
   | Map renders (`map.render`, `canvas.view`, layout label checks) | the render job's own threads; only the wait changed | `cancelWithoutBlocking` |
   | Vector file writes (`layers.export`, copies for the 3D view) | `QgsVectorFileWriterTask`, as "Save Features As" does | task |
   | `map.render_3d` | the child process, as before; its pipes are read on a plain thread | kills the child |
   | Downloads with `urllib` (`web`, `coverage`, `stac`), GDAL reads of remote scenes, PNG encoding of large images | a plain Python thread (no QGIS or Qt object is touched) | flag, or the thread is left to end |

   Algorithms flagged `NoThreading` and hosts without an event loop (headless, workers) keep
   the blocking path. Results are the same on both paths (tested).
2. **What can happen during a wait is handled, not hoped away:**
   - *Another request arrives:* the desktop server queues it; it runs after the waiting call
     (ADR-0027, decision 3). Only `tools.cancel` is handled at once.
   - *The user removes a layer the call uses:* the layer is taken from the project but kept
     alive until the work has stopped; the work is cancelled; the call fails with
     `layer_removed`.
   - *The user closes or replaces the project:* the call fails with `project_closed`.
   - *The user cancels* (Cancel in the MCP for QGIS panel, or QGIS's task manager), *the client
     cancels* (`tools.cancel`) *or disconnects:* the work is stopped; the call fails with
     `cancelled`.
   - *The change journal* (ADR-0026) stops recording during a wait and takes the project as
     the user left it as the call's starting point. What the user did meanwhile is not
     logged as the agent's change, reverted with it, or rolled back when the call fails. A
     call that had already changed the project before it waited keeps recording.
   - The user-activity tracker runs during a wait, so the agent is told what the user did.
3. **Measured** in a QGIS window (300,000 features; longest freeze of the GUI thread before
   and after): Processing buffer 1.6 s to 0.03 s; `map.render` 2.0 s to 0.10 s;
   `map.render_3d` 14 s to 0.07 s; `layers.export` 3.4 s to 0.08 s.
4. **Still blocking**, because QGIS offers no safe way off the GUI thread: `layout.export`
   and its preview (5 to 9 s for a large map), expression evaluation over many features
   (`expressions.aggregate`, `fields.calculate`), and statistics of large layers.
