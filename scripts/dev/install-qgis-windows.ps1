# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
#
# Install QGIS for Windows (the standalone OSGeo4W installer from download.osgeo.org), silently.
# The Windows twin of install-qgis-ubuntu.sh; CI uses it too. Needs an elevated PowerShell.
#
#   scripts\dev\install-qgis-windows.ps1                      # the newest release
#   scripts\dev\install-qgis-windows.ps1 -Series 3.44         # the newest 3.44.x (LTR)
#   scripts\dev\install-qgis-windows.ps1 -Series 3.44 -ResolveOnly   # only print which one
#
# It picks the newest installer of the series, checks its SHA-256 against the published one,
# and installs to "C:\Program Files\QGIS x.y.z". An install that is already there is kept.
# With GITHUB_OUTPUT set (GitHub Actions) it also writes msi=, version= and root= there.
param(
    [string]$Series = 'latest',      # 'latest', or a major.minor such as 3.44 or 4.4
    [string]$Msi = '',               # a given installer file name (skips the search)
    [string]$Download = "$env:TEMP\qgis-installer",
    [switch]$ResolveOnly
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with a progress bar
$base = 'https://download.osgeo.org/qgis/windows/'

function Write-Output-Value([string]$name, [string]$value) {
    # UTF-8 without a byte-order mark (Out-File -Encoding utf8 writes one in Windows PowerShell)
    if ($env:GITHUB_OUTPUT) { [IO.File]::AppendAllText($env:GITHUB_OUTPUT, "$name=$value`n") }
}

if (-not $Msi) {
    $links = (Invoke-WebRequest -UseBasicParsing -Uri $base).Links.href
    $found = foreach ($href in $links) {
        if ($href -match '^QGIS-OSGeo4W-(\d+)\.(\d+)\.(\d+)-(\d+)\.msi$') {
            [pscustomobject]@{
                Name = $href; Series = "$($Matches[1]).$($Matches[2])"
                Version = [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])"; Build = [int]$Matches[4]
            }
        }
    }
    if ($Series -ne 'latest') { $found = $found | Where-Object Series -eq $Series }
    $pick = $found | Sort-Object Version, Build | Select-Object -Last 1
    if (-not $pick) { throw "No QGIS installer for series '$Series' at $base" }
    $Msi = $pick.Name
}
if ($Msi -notmatch '^QGIS-OSGeo4W-(\d+\.\d+\.\d+)-\d+\.msi$') { throw "Not a QGIS installer name: $Msi" }
$version = $Matches[1]
$root = "C:\Program Files\QGIS $version"
Write-Host "QGIS installer: $Msi (QGIS $version)"
Write-Output-Value 'msi' $Msi
Write-Output-Value 'version' $version
Write-Output-Value 'root' $root
if ($ResolveOnly) { exit 0 }

$launcher = Get-ChildItem "$root\bin" -Filter 'python-qgis*.bat' -ErrorAction SilentlyContinue
if ($launcher) {
    Write-Host "QGIS $version is already installed in $root"
    exit 0
}

# Download (kept in -Download, so a cache can keep it) and check it.
New-Item -ItemType Directory -Force -Path $Download | Out-Null
$file = Join-Path $Download $Msi
$sumName = $Msi -replace '\.msi$', '.sha256sum'
# curl.exe, not Invoke-WebRequest: Windows PowerShell 5.1 returns this file as bytes, not text.
$sumText = & curl.exe -fsSL --retry 3 ($base + $sumName)
if ($LASTEXITCODE -or -not $sumText) { throw "Could not read the checksum $base$sumName" }
$expected = ("$sumText".Trim() -split '\s+')[0].ToLower()
if ($expected -notmatch '^[0-9a-f]{64}$') { throw "Unexpected checksum file content: $sumText" }
if ((Test-Path $file) -and ((Get-FileHash $file -Algorithm SHA256).Hash.ToLower() -ne $expected)) {
    Write-Host 'The kept installer does not match its checksum; downloading it again.'
    Remove-Item $file
}
if (-not (Test-Path $file)) {
    Write-Host "Downloading $base$Msi"
    & curl.exe -fsSL --retry 3 -o $file ($base + $Msi)
    if ($LASTEXITCODE) { throw "Download failed ($LASTEXITCODE)" }
}
$actual = (Get-FileHash $file -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $expected) { throw "SHA-256 mismatch for ${Msi}: $actual, expected $expected" }
Write-Host 'Checksum OK.'

# Install silently. 3010 means "done, a restart is suggested", which QGIS does not need.
$log = Join-Path $Download "$Msi.log"
Write-Host "Installing to $root (several minutes) ..."
$proc = Start-Process msiexec.exe -Wait -PassThru -ArgumentList @('/i', "`"$file`"", '/qn', '/norestart', '/l*v', "`"$log`"")
if ($proc.ExitCode -notin 0, 3010) {
    if ($proc.ExitCode -eq 1925 -or $proc.ExitCode -eq 1603) {
        Write-Host 'Run this from an elevated PowerShell (Run as administrator).'
    }
    Get-Content $log -Tail 30 -ErrorAction SilentlyContinue
    throw "msiexec failed with code $($proc.ExitCode); log: $log"
}
if (-not (Get-ChildItem "$root\bin" -Filter 'python-qgis*.bat' -ErrorAction SilentlyContinue)) {
    throw "The installer finished, but $root\bin has no python-qgis launcher."
}
Write-Host "QGIS $version installed in $root"
