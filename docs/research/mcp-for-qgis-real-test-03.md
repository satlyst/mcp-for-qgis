# MCP for QGIS real-data test 03: the job engine

- **Date:** 2026-12-10
- **Build:** branch `feat/job-engine`, QGIS 3.44.16 headless, GDAL 3.4.1
- **Method:** the agent script against the real `mcp-for-qgis serve`, with 2 workers.
- **Data:** Copernicus GLO-30 tile N30E079, read remotely through `/vsicurl/`, warped to UTM
  (30 m), then slope, hillshade and GRASS `r.watershed`. Deleted after the test.

## Result

| Check | Result |
| --- | --- |
| Remote warp with `wait=0` | handle in 0.3 s; finished via `jobs_status` after 16.7 s; layer added |
| Interactive host during the warp | `project_info`, `layers_list`, `jobs_list` answered at once |
| Slope and hillshade started together | ran in parallel on 2 workers; progress reached the client |
| `r.watershed` (MFD, threshold 50) cancelled after 3 s | the real `r.watershed` process (1 → 0), the worker's temp folder (6 entries → 0) and the staging folder (1 → 0) were all gone; nothing left in `/tmp` |
| Short run | result returned inline, as before |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F22 | `RESAMPLING: "Bilinear"` was refused, although only "Bilinear (2x2 Kernel)" starts with it | low | an unambiguous start of an enum label (case-insensitive) is accepted, with an info `enum_matched` warning |
| F23 | A killed worker left its QGIS temporary folder in `/tmp` (40 MB of GRASS data) | medium | each worker has a private `TMPDIR`, deleted when it stops; workers run in their own process group, which is killed as a whole |
| F24 | An old `acc.tfw` world file blocked a new `acc.tif` from being moved into place | medium | only planned output files count as conflicts; stale sidecars are replaced, with an info warning |

**A false alarm, recorded so it is not repeated:** `pgrep -f r.watershed` first appeared to
show GRASS processes outliving their worker. It was matching my own shell, whose command line
contained the text. Count processes by executable name instead (`ps -eo comm`).
