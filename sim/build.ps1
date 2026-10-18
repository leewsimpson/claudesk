#!/usr/bin/env pwsh
# Builds sim/build/<project>-sim.exe: the desktop simulator for a firmware
# project's unmodified src/main.cpp. Plain g++ + Win32 GDI, zero third-party
# dependencies (no CMake/make/ninja/SDL).
#
# Usage: sim/build.ps1 [ProjectDir]
#   ProjectDir - path to a PlatformIO firmware project containing
#                src/main.cpp and include/. Relative paths resolve against
#                the repo root. Default: usage-display
param(
    [string]$ProjectDir = "usage-display"
)
$ErrorActionPreference = "Stop"

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RootDir

$ProjectArg = $ProjectDir
if (-not [System.IO.Path]::IsPathRooted($ProjectDir)) {
    $ProjectDir = Join-Path $RootDir $ProjectDir
}
$ProjectDir = $ProjectDir.TrimEnd('/', '\')

$MainCpp = Join-Path $ProjectDir "src/main.cpp"
if (-not (Test-Path $MainCpp)) {
    Write-Error "no src/main.cpp found for project '$ProjectArg' (looked for: $MainCpp)"
    exit 1
}

$GFX = Join-Path $RootDir "vendor-repo/examples/arduino/libraries/GFX_Library_for_Arduino/src"

$ProjectName = Split-Path $ProjectDir -Leaf
$BuildDir = "sim/build"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
$Out = Join-Path $BuildDir "$ProjectName-sim.exe"

$srcs = @(
    "sim/src/sim_main.cpp",
    "sim/src/png_write.cpp",
    "sim/src/sim_runtime.cpp",
    $MainCpp,
    "$GFX/Arduino_GFX.cpp",
    "$GFX/Arduino_G.cpp",
    "$GFX/canvas/Arduino_Canvas.cpp",
    "$GFX/Arduino_DataBus.cpp"
)

g++ -std=gnu++17 -O2 -Wall `
    -Isim/include -Isim/shim -I"$ProjectDir/include" -I"$GFX" `
    @srcs `
    -lgdi32 -luser32 -lwinmm `
    -o $Out

if ($LASTEXITCODE -ne 0) {
    Write-Error "build failed (exit $LASTEXITCODE)"
    exit $LASTEXITCODE
}

Write-Host "built $Out"
