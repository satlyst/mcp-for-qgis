# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
#
# Development setup on Windows: a venv on QGIS's own Python (so PyQGIS is importable) with the
# workspace installed in editable mode. Safe to re-run. The Windows twin of setup.sh.
#
#   powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1 -QgisRoot "C:\Program Files\QGIS 3.44.16"
#
# QGIS for Windows: the standalone installer from https://qgis.org/download/ (it installs to
# "C:\Program Files\QGIS x.y.z") or the OSGeo4W network installer (C:\OSGeo4W). Without
# -QgisRoot (or $env:QGIS_ROOT) OSGeo4W is used if present, else the newest "QGIS x.y.z".
# Running it again with another -QgisRoot moves the venv to that QGIS.
param(
    [string]$QgisRoot = $env:QGIS_ROOT
)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..\..')

$env:PYTHONNOUSERSITE = '1'   # a pip-installed PyQt in the user site breaks `import qgis.core`
# Python variables of this shell (another venv, a conda env) must not reach QGIS's Python.
foreach ($name in 'PYTHONHOME', 'PYTHONPATH', 'PYTHONEXECUTABLE', 'VIRTUAL_ENV') {
    Remove-Item "Env:$name" -ErrorAction SilentlyContinue
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $local = Join-Path $env:USERPROFILE '.local\bin'
    if (Test-Path (Join-Path $local 'uv.exe')) { $env:PATH = "$local;$env:PATH" }
    else {
        Write-Host 'uv is required: powershell -c "irm https://astral.sh/uv/install.ps1 | iex"' -ForegroundColor Red
        exit 1
    }
}

# Find the QGIS install.
$roots = @()
if ($QgisRoot) { $roots += $QgisRoot }
else {
    $roots += 'C:\OSGeo4W', 'C:\OSGeo4W64'
    $roots += Get-ChildItem 'C:\Program Files\QGIS *' -Directory -ErrorAction SilentlyContinue |
        Sort-Object { try { [version]($_.Name -replace '^QGIS\s+', '') } catch { [version]'0.0' } } -Descending |
        ForEach-Object FullName
}
$root = $null; $bat = $null
foreach ($r in $roots) {
    foreach ($name in 'python-qgis-ltr.bat', 'python-qgis.bat') {
        $candidate = Join-Path $r "bin\$name"
        if (Test-Path $candidate) { $root = $r; $bat = $candidate; break }
    }
    if ($bat) { break }
}
if (-not $bat) {
    Write-Host 'No QGIS install found. Install QGIS 3.40+ (https://qgis.org/download/) or pass -QgisRoot.' -ForegroundColor Red
    exit 1
}

# QGIS's launcher sets PATH, PYTHONHOME, PYTHONPATH, ... ; ask it which Python it runs.
# bin\python3.exe needs PYTHONHOME; the one in sys.base_prefix stands alone, so a venv works on it.
$probe = 'import os,sys; p=os.path.join(sys.base_prefix,''python.exe''); print(os.path.realpath(p if os.path.isfile(p) else sys.executable))'
$qgisPython = (& $bat -c $probe | Select-Object -Last 1).Trim()
$qgisVersion = (& $bat -c 'from qgis.core import Qgis; print(Qgis.version())' 2>$null | Select-Object -Last 1)
Write-Host "QGIS install : $root"
Write-Host "QGIS Python  : $qgisPython"
if ($qgisVersion) { Write-Host "QGIS version : $qgisVersion" }
else { Write-Warning "$bat cannot import qgis.core; QGIS tests will be skipped." }

# A venv made on another QGIS (or another Python) is replaced.
$cfg = '.venv\pyvenv.cfg'
if (Test-Path $cfg) {
    $venvHome = ((Get-Content $cfg | Where-Object { $_ -match '^\s*home\s*=' }) -replace '^\s*home\s*=\s*', '').Trim()
    if ($venvHome -ne (Split-Path $qgisPython)) {
        Write-Host "The venv was made on $venvHome; making it again on this QGIS."
        Remove-Item -Recurse -Force .venv
    }
}
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    uv venv --python $qgisPython --system-site-packages .venv
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
uv sync
if ($LASTEXITCODE) { exit $LASTEXITCODE }

# Every Python of this venv starts with QGIS's environment (see the script for why).
& .venv\Scripts\python.exe scripts\dev\windows_venv_env.py
if ($LASTEXITCODE) { exit $LASTEXITCODE }

Write-Host ''
Write-Host 'Done. Try:  uv run mcp-for-qgis doctor'
