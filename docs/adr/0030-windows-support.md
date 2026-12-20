# ADR-0030: Windows support

- **Status:** Accepted
- **Date:** 2026-12-16

## Context

MCP for QGIS was built and tested on Linux. Most QGIS users work on Windows, so the server, the
headless host and the Desktop plugin must work there the same way. A first run on Windows 11
with the QGIS 3.44.16 and 4.4.0 installers (OSGeo4W layout, `C:\Program Files\QGIS x.y.z`)
showed where Windows differs:

- **QGIS's Python does not import `qgis` as it is.** `bin\python-qgis[-ltr].bat` first runs
  `o4w_env.bat` and `etc\ini\*.bat`: they replace `PATH` and set `PYTHONHOME`, `PYTHONPATH`,
  `QGIS_PREFIX_PATH`, `QT_PLUGIN_PATH`, `GDAL_DATA`, `PROJ_DATA` and more. The scripts differ
  between releases (Qt5 `qt5.bat`, Qt6 `qt6_env.bat`, `apps\qgis-ltr` or `apps\qgis`).
- **GRASS is left out by the Python launcher.** Only `qgis.bat` and `qgis_process-qgis.bat`
  call GRASS's `etc\env.bat`; without `GISBASE` the GRASS provider stays inactive.
- **Foreign DLLs break QGIS's Python.** Its `sitecustomize.py` makes every folder on `PATH` a
  DLL folder. With Git, Anaconda or PostgreSQL on `PATH`, `import ssl` failed with "procedure
  not found" (a wrong `libcrypto`). QGIS's launchers avoid this with their clean `PATH`.
- **Processes.** There are no process groups and no `SIGTERM`/`SIGKILL`; `os.getppid()` never
  changes when the parent exits; `os.kill(pid, 0)` terminates the process; a virtualenv's
  `python.exe` is a launcher whose child is the real interpreter; a child that inherits a pipe
  as stdin stalls at start while its parent waits to read that pipe (a 3D render hung).
- **Paths.** QGIS writes `C:/dir/file`, Windows and `pathlib` write `C:\dir\file`, case does
  not matter, a drive letter has a colon, and `/tmp/x` is not absolute. File modes do not exist.

## Decision

1. **The environment comes from QGIS's own launcher** (`mcp_for_qgis.qgis_env`). The server runs
   `python-qgis[-ltr].bat` once, from the system's basic variables only, and reads back what it
   set; then GRASS's `env.bat` in the same way, with GRASS's `lib` and `bin` first on `PATH`
   as `qgis.bat` does. Nothing of the scripts is copied. `HostClient` and the discovery probe
   start the real `python.exe` (`sys.base_prefix`, long path) with these variables; a
   virtualenv does not get `PYTHONHOME` and `PYTHONEXECUTABLE`. Installs are found in
   `MCP_FOR_QGIS_QGIS_ROOT`, `OSGEO4W_ROOT`, `C:\OSGeo4W` and `C:\Program Files\QGIS *`, newest first.
2. **The development venv starts with that environment.** `scripts/dev/setup.ps1` (the twin of
   `setup.sh`) makes the venv on QGIS's Python and writes a `sitecustomize.py` into it
   (`scripts/dev/windows_venv_env.py`): clean `PATH`, the launcher's variables, DLL folders,
   `sys.path`. So `uv run pytest` and `uv run mcp-for-qgis ...` work as on Linux. The user's `PATH`
   is kept in `MCP_FOR_QGIS_USER_PATH`; `mcp-for-qgis install` uses it to find `claude` and `code`.
3. **Processes.** A host and its children are killed with `taskkill /T` (only while the host
   runs: afterwards the process id may be reused). The host's parent watch holds process
   handles, and watches the launcher's parent when it runs in a virtualenv. `pid_alive` waits
   on a handle. The HTTP server also stops cleanly on Ctrl+Break (`SIGBREAK`). No child ever
   inherits the stdin of the server (the MCP stream) or of a host (the protocol pipe).
4. **Paths.** Two paths are compared through `mcp_for_qgis_host.paths.real_key` (real path, case
   folded and separators unified on Windows): protected layers, allowed folders, the changes
   log, database identity. Sources are split with QGIS's `decodeUri`, never on `:`. Results
   give the project file as the platform writes it. Secrets that rely on file modes on POSIX
   (the HTTP connection file, the Desktop connection file) live under `%LOCALAPPDATA%\mcp-for-qgis`,
   which only the user can read.
5. **The Desktop plugin's "Connect an AI client"** runs `mcp-for-qgis` with the user's environment
   (`PATH` from the registry, no QGIS Python variables), because QGIS Desktop itself runs with
   the launcher's. The 3D render's child Python is told where the `qgis` package is: QGIS
   Desktop puts that folder on `sys.path` itself, not in the environment. The plugin's
   development install enables it in `QGIS3.ini` or `QGIS4.ini`, whichever the profile uses,
   and links the sources with directory junctions when symbolic links are not allowed.
6. **Repository.** `.gitattributes` keeps LF line endings on every platform. Tests that need
   POSIX-only things (file modes, symbolic links without the privilege) skip those parts on
   Windows; the rest of the suite runs unchanged.

## Alternatives considered

- **Copy the launcher's variables into our code:** breaks with each QGIS release (it already
  differs between 3.44 and 4.4).
- **Start hosts through the `.bat`:** `cmd.exe` cannot pass a multi-line `-c` script, and
  killing the batch's `cmd.exe` leaves QGIS running.
- **Keep the user's `PATH` after QGIS's:** the DLL search order among added folders is not
  defined, so a foreign DLL could still be loaded. QGIS Desktop does not do it either.
- **Run the virtualenv's base interpreter directly (`__PYVENV_LAUNCHER__`):** one process less,
  but an undocumented CPython detail. The launcher is handled instead (tree kill, handles).
- **A wrapper script around every command (`qgis-env.cmd uv run ...`):** client configs written
  by `mcp-for-qgis install` would not use it.

## Consequences

- One code path serves QGIS 3.40 to 4.x on Windows, LTR and latest, MSI and OSGeo4W.
- A host on Windows has QGIS's `PATH`: programs outside QGIS (PowerShell, Git) are not found by
  name inside it, exactly as in QGIS Desktop.
- Reading the launcher costs about one second, once per server start.
- After QGIS is upgraded or moved, run `setup.ps1` again (it rebuilds the venv on the new one).
- Checked on Windows 11 with QGIS 3.44.16 (Qt 5) and 4.4.0 (Qt 6): the whole test suite, and a
  real QGIS Desktop 4.4 driven through `mcp-for-qgis serve --desktop` (layers, native and GRASS
  Processing, canvas image, 3D view, project save). QGIS 4.4 also needed two changes that are
  not about Windows: `QgsGeometry.equals` is deprecated for `isExactlyEqual`, and a model's
  file path comes with forward slashes.
- CI runs on Windows too: unit tests and mypy (`windows`), and the QGIS suite on the current
  LTR and the newest release (`windows-qgis`). That job installs QGIS with
  `scripts/dev/install-qgis-windows.ps1` (newest installer of the series, SHA-256 checked,
  cached) and sets it up with `setup.ps1`, the way the README tells users.
- Not covered yet: PostGIS tests on Windows (runners cannot run Linux service containers; the
  Linux job covers them), network tests, and macOS.
- Not solved here (true on Linux too): a server installed outside QGIS's Python needs
  `mcp-for-qgis-host` installed into QGIS's Python, which on Windows is under `Program Files`.
