# MCP for QGIS real-data test 06: `mcp-for-qgis doctor` / `system.diagnose`

- **Date:** 2026-12-10
- **Build:** branch `feat/doctor`, QGIS 3.44.16, GDAL 3.4.1, PROJ 8.2.1
- **Method:** `mcp-for-qgis doctor` run on this machine as it is, then with faults injected through
  the environment; unit tests inject the faults that cannot be made safely on a real install

## Checks

PyQt shadowing, NumPy against GDAL (a real `gdal_array` round trip), Processing providers
(native, gdal, grass), the GRASS binaries behind the GRASS provider, PROJ (database and a known
transform), key GDAL drivers, QGIS's temp folder (exists, writable, free space) and optionally a
timed remote COG read. Each problem comes with a fix. Failures are critical warnings and make
`doctor` exit 1.

## Result

| Run | Result |
| --- | --- |
| Healthy machine, `--network` | all OK; 729 algorithms; remote 256x256 block read in 1.9–2.3 s |
| `PROJ_DATA` / `PROJ_LIB` pointing at an empty folder | PROJ OK: correct, since QGIS sets its own PROJ paths |
| `TMPDIR` unwritable | **first reported OK** (F30), now FAIL with a fix |
| Low disk, missing driver, broken NumPy, GRASS without binaries, unreachable remote (unit tests) | WARN / WARN / FAIL / FAIL / FAIL |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F30 | With `TMPDIR` unwritable the doctor said "33 GiB free in /tmp". Python's `tempfile` silently falls back to `/tmp`; QGIS (`QDir.tempPath()`) does not, so Processing would fail. A missing `TMPDIR` makes `QDir.tempPath()` return an empty string | medium | check the folder QGIS uses, falling back to the raw `TMPDIR` |
