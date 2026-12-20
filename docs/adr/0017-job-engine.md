# ADR-0017: Job engine: plan on the interactive host, run on killable workers

- **Status:** Accepted
- **Date:** 2026-12-10
- **Implements:** [ADR-0009](0009-threading-and-long-running-jobs.md) (job handles) and the
  worker pool of [ADR-0012](0012-process-architecture-v2.md)

## Context

A long Processing run on the interactive host blocked every other call. A hung GDAL or GRASS
call could not be interrupted. A client timeout lost the result (benchmark L-03, L-41, L-45,
L-52, L-57). Workers have their own QGIS process, so they do not see the agent's project.

## Decision

1. **Plan where the project lives.** `processing.plan` (also a public dry-run tool) runs
   every check `processing.run` does on the interactive host and returns a portable plan:
   - layers replaced by their data sources (`layerToStringIdentifier`);
   - the destination and a staging path for each output;
   - the project CRS and ellipsoid.

   Invalid calls fail before any job exists.
2. **Run on a worker.** The worker pool (server side) starts headless hosts on demand
   (default 2, `--workers`) and stops them after 5 idle minutes. A worker sets the plan's CRS
   and ellipsoid, then runs `processing.run` on the plan.
3. **Atomic outputs.** Workers write into a hidden `.mcp-for-qgis-<token>/` folder next to each
   destination. On success the server moves the files into place. A planned output that
   appeared meanwhile blocks the move; stale sidecars do not. Then the server adds the layers
   to the interactive project. Failures and cancellations delete the staging folder.
4. **Handles, not timeouts.** `processing.run` waits up to `wait` seconds (default 45,
   `--job-wait`) and returns either the full result or a job handle. `jobs.status` (with
   `wait`, at most 300 s), `jobs.list` and `jobs.cancel` manage jobs. If the client cancels a
   waiting request, the job is cancelled too.
5. **Cancellation kills.** Cancelling a running job kills the worker's whole process group,
   GRASS and GDAL children included. Each worker has a private `TMPDIR`, which is deleted when
   the worker stops, so killed runs leave no scratch data.
6. **Fallback.** A plan that cannot leave the process (an in-memory layer as input) runs on
   the interactive host as before, with an info warning.

## Consequences

- Each worker costs about 150–300 MB of memory while alive.
- Temporary outputs live in `<tmp>/processing_mcp_for_qgis_<id>/` and are deleted when the server
  stops, like QGIS temporary outputs. `project.save` already warns about them.
- Progress from workers reaches MCP clients as `notifications/progress`.
- Not yet: batches with per-item status and resume, job persistence across server restarts.
