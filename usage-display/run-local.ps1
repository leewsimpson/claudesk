#!/usr/bin/env pwsh
# run-local.ps1 -- one-command local launcher for usage-display: builds
# the sim if needed, starts the Python bridge writing a feed file, launches
# the sim tailing that feed file (window by default, or headless capture),
# and cleans up the bridge process + feed file on exit.
#
# PowerShell 7+. Works from the repo root OR from usage-display/ --
# paths are resolved from this script's own location ($PSScriptRoot), not the
# caller's working directory (same pattern as sim/build.ps1).
#
# Usage: usage-display/run-local.ps1 [--fake] [--headless] [sim args...]
#   --fake      pass --fake to the bridge (synthetic data, no real session/API
#               polling)
#   --headless  headless capture instead of a window: adds
#               --headless --frames 300 --every 50 --out sim/out/usage to the
#               sim invocation instead of opening a window. Override any of
#               those by passing your own --frames/--every/--out among the
#               pass-through args (last one wins, sim processes them in order).
#   anything else is forwarded verbatim to the sim executable, e.g.
#     ./run-local.ps1 --scale 2
#     ./run-local.ps1 --headless --frames 900 --every 30
#
# Deliberately takes ALL args through one ValueFromRemainingArguments catch-all
# and matches --fake/--headless by hand below, rather than declaring them as
# real [switch] parameters -- PowerShell's parameter binder does unambiguous
# prefix matching (e.g. a bare `-h` pass-through meant for the sim's own
# `-h`/--help would silently bind to a declared `-Headless` switch instead of
# flowing through). Both the `--fake`/`--headless` (bash-style) and
# `-Fake`/`-Headless` (PowerShell-style) spellings are accepted.
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AllArgs = @()
)
$ErrorActionPreference = "Stop"

$Fake = $false
$Headless = $false
$PassThru = @()
foreach ($a in $AllArgs) {
    if ($a -eq '--fake' -or $a -eq '-Fake') {
        $Fake = $true
    } elseif ($a -eq '--headless' -or $a -eq '-Headless') {
        $Headless = $true
    } else {
        $PassThru += $a
    }
}

$ScriptDir = $PSScriptRoot
$RootDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$ProjectDir = Join-Path $RootDir "usage-display"

$SimExe = Join-Path $RootDir "sim/build/usage-display-sim.exe"
$MainCpp = Join-Path $ProjectDir "src/main.cpp"
$BridgePy = Join-Path $RootDir "bridge/claude_usage_bridge.py"
$FeedDir = Join-Path $RootDir "sim/out/usage"
$FeedFile = Join-Path $FeedDir "bridge-feed.txt"

# ---------------------------------------------------------------------------
# Find python. Try `python` then `python3`; some Windows setups have a
# `python3` App Execution Alias on PATH that exists but fails when actually
# invoked (opens the Store instead of running), so presence on PATH alone
# isn't enough -- confirm it runs.
# ---------------------------------------------------------------------------
function Find-Python {
    foreach ($cand in @("python", "python3")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            & $cmd.Source --version *> $null
            if ($LASTEXITCODE -eq 0) { return $cmd.Source }
        } catch {
            continue
        }
    }
    return $null
}
$PythonExe = Find-Python
if (-not $PythonExe) {
    Write-Error "python not found on PATH -- install Python 3 and make sure 'python' (or 'python3') actually runs (Windows' App Execution Alias stub doesn't count), then retry"
    exit 1
}

# ---------------------------------------------------------------------------
# Build the sim if it's missing or older than the sketch.
# ---------------------------------------------------------------------------
if (-not (Test-Path $MainCpp)) {
    Write-Error "$MainCpp not found -- the firmware sketch hasn't been written yet, nothing to build or run"
    exit 1
}

$needBuild = $false
if (-not (Test-Path $SimExe)) {
    $needBuild = $true
} else {
    $simTime = (Get-Item $SimExe).LastWriteTimeUtc
    $mainTime = (Get-Item $MainCpp).LastWriteTimeUtc
    if ($mainTime -gt $simTime) { $needBuild = $true }
}
if ($needBuild) {
    Write-Host "building $SimExe ..."
    & (Join-Path $RootDir "sim/build.ps1") usage-display
    if ($LASTEXITCODE -ne 0) {
        Write-Error "sim build failed (exit $LASTEXITCODE)"
        exit $LASTEXITCODE
    }
}
if (-not (Test-Path $SimExe)) {
    Write-Error "build did not produce $SimExe"
    exit 1
}

if (-not (Test-Path $BridgePy)) {
    Write-Error "$BridgePy not found -- the bridge script hasn't been written yet, cannot start it"
    exit 1
}

# ---------------------------------------------------------------------------
# Start the bridge in the background, writing the feed file the sim tails.
# ---------------------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $FeedDir | Out-Null
if (Test-Path $FeedFile) { Remove-Item $FeedFile -Force }

$BridgeArgList = @($BridgePy, "--out", $FeedFile)
if ($Fake) { $BridgeArgList += "--fake" }

Write-Host "starting bridge: $PythonExe $($BridgeArgList -join ' ')"
$BridgeProc = Start-Process -FilePath $PythonExe -ArgumentList $BridgeArgList -PassThru -NoNewWindow

try {
    # -------------------------------------------------------------------
    # Launch the sim tailing the feed file.
    # -------------------------------------------------------------------
    $SimArgs = @("--serial-tail", $FeedFile)
    if ($Headless) {
        $OutDir = Join-Path $RootDir "sim/out/usage"
        New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
        $SimArgs += @("--headless", "--frames", "300", "--every", "50", "--out", $OutDir)
    }
    $SimArgs += $PassThru

    Write-Host "launching sim: $SimExe $($SimArgs -join ' ')"
    & $SimExe @SimArgs
    $simExitCode = $LASTEXITCODE
}
finally {
    if ($BridgeProc -and -not $BridgeProc.HasExited) {
        try { Stop-Process -Id $BridgeProc.Id -Force -ErrorAction Stop } catch {}
    }
    if (Test-Path $FeedFile) { Remove-Item $FeedFile -Force -ErrorAction SilentlyContinue }
}

exit $simExitCode
