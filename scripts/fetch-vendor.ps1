#!/usr/bin/env pwsh
# Fetches Waveshare's ESP32-S3-Touch-AMOLED-1.75 repo into ./vendor-repo at a
# pinned commit. Only examples/arduino/ is checked out: it holds the bundled
# Arduino libraries (Arduino_GFX, SensorLib, ...) that both the firmware
# (platformio.ini lib_extra_dirs) and the desktop simulator compile against.
# LVGL and its display driver are version-coupled, so the pin matters.
#
# Usage: ./scripts/fetch-vendor.ps1      (safe to re-run)
$ErrorActionPreference = "Stop"

$RepoUrl = "https://github.com/waveshareteam/ESP32-S3-Touch-AMOLED-1.75.git"
$Commit = "e4344e70c2fa78a13e8a06566507f1ba8af6672a"

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Dest = Join-Path $RootDir "vendor-repo"

function Invoke-Git {
    git @args
    if ($LASTEXITCODE -ne 0) { throw "git $args failed (exit $LASTEXITCODE)" }
}

if (-not (Test-Path (Join-Path $Dest ".git"))) {
    Invoke-Git clone --filter=blob:none --no-checkout $RepoUrl $Dest
}

Push-Location $Dest
try {
    Invoke-Git sparse-checkout set examples/arduino
    git fetch --filter=blob:none origin $Commit 2>$null
    Invoke-Git -c advice.detachedHead=false checkout $Commit
    Write-Host "vendor-repo ready at $(git rev-parse --short HEAD)"
}
finally {
    Pop-Location
}
