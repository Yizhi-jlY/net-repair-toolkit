$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
$RootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\')
$BuildOutputDirs = @($RootFull, (Join-Path $RootFull 'dist'), (Join-Path $RootFull 'release'))
$KnownExePaths = @()
foreach ($directory in $BuildOutputDirs) {
  if (Test-Path -LiteralPath $directory) {
    $KnownExePaths += Get-ChildItem -LiteralPath $directory -Force -File -Filter '*.exe' |
      ForEach-Object { [IO.Path]::GetFullPath($_.FullName) }
  }
}
$RunningTools = Get-CimInstance Win32_Process | Where-Object {
  $_.ExecutablePath -and
  ([IO.Path]::GetFullPath($_.ExecutablePath) -in $KnownExePaths)
}
foreach ($item in $RunningTools) {
  $process = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
  if (-not $process) { continue }
  Write-Host "Closing running toolkit EXE: $($item.ExecutablePath)"
  try { [void]$process.CloseMainWindow() } catch {}
  try { $process.WaitForExit(8000) | Out-Null } catch {}
  # The process can exit between the wait above and the checks below; treat an
  # already-exited process as closed instead of failing the whole build.
  $process.Refresh()
  if ($process.HasExited) { continue }
  try {
    Stop-Process -Id $item.ProcessId -ErrorAction Stop
    Wait-Process -Id $item.ProcessId -Timeout 10 -ErrorAction SilentlyContinue
  } catch {
    # Stop-Process throws only when the close genuinely failed; an exit during
    # the race window surfaces here as a missing process, which is fine.
  }
  if (Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue) {
    throw "无法关闭正在运行的网络检修工具：$($item.ExecutablePath)"
  }
}

# Closing the toolkit leaves its ssh -R tunnels orphaned; they keep holding the
# remote listen ports and force the next repair onto a new port. Kill only the
# tunnels recorded in the watchdog stores, and only if they are ssh processes.
$storeRoot = Join-Path $env:LOCALAPPDATA 'CodexNetwork'
if (Test-Path -LiteralPath $storeRoot) {
  Get-ChildItem -LiteralPath $storeRoot -Directory | ForEach-Object {
    $statusFile = Join-Path $_.FullName 'status.json'
    if (-not (Test-Path -LiteralPath $statusFile)) { return }
    try {
      $tunnelPid = (Get-Content -LiteralPath $statusFile -Raw | ConvertFrom-Json).tunnel_pid
      if (-not $tunnelPid) { return }
      $tunnel = Get-Process -Id $tunnelPid -ErrorAction SilentlyContinue
      if ($tunnel -and $tunnel.ProcessName -eq 'ssh') {
        Stop-Process -Id $tunnelPid -Force -Confirm:$false
        Write-Host "Stopped orphaned tunnel from store $($_.Name): ssh PID $tunnelPid"
      }
    } catch {}
  }
}
$py = 'C:\Users\yjl18\AppData\Local\Programs\Python\Python313\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }
& $py -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "dependency installation failed" }
$sep = ';'
$ico = Join-Path $Root 'assets\app.ico'
$iconArg = @()
if (Test-Path $ico) { $iconArg = @("--icon", $ico) }
$manifest = Join-Path $Root 'assets\app.manifest'
$manifestArg = @()
if (Test-Path $manifest) { $manifestArg = @("--manifest", $manifest) }
& $py -m PyInstaller --noconfirm --clean --windowed --onefile --name 'NetRepairToolkit' `
  @iconArg `
  @manifestArg `
  --add-data "resources${sep}resources" `
  --hidden-import engine `
  --hidden-import engine.common `
  --hidden-import engine.check_round `
  --hidden-import engine.codex_ide `
  --hidden-import html.parser `
  --hidden-import engine.abc_local `
  --hidden-import engine.codex_wrap `
  --hidden-import engine.ydrive `
  --hidden-import engine.diagnose `
  --hidden-import engine.cursor_ssh `
  --hidden-import engine.ports `
  --hidden-import engine.cisco `
  --hidden-import engine.roles `
  --hidden-import engine.captive `
  --hidden-import engine.problems `
  --hidden-import engine.win32_net `
  --hidden-import engine.antigravity_diag `
  --hidden-import shlex `
  --hidden-import argparse `
  --hidden-import uuid `
  --hidden-import hashlib `
  --hidden-import contextlib `
  --hidden-import json `
  --hidden-import pathlib `
  --hidden-import urllib `
  --hidden-import urllib.parse `
  --hidden-import select `
  --hidden-import struct `
  app.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
$exe = Join-Path $Root 'dist\NetRepairToolkit.exe'
if (-not (Test-Path $exe)) {
  $exe = Join-Path $Root 'dist\NetRepairToolkit\NetRepairToolkit.exe'
}
if (-not (Test-Path $exe)) { throw "build failed, exe missing" }
& $py (Join-Path $Root 'copy_release.py')
if ($LASTEXITCODE -ne 0) { throw "Copying the built EXE failed; close any running toolkit EXE and retry." }
$canonicalItem = Get-ChildItem -LiteralPath $Root -File -Filter '*.exe' |
  Where-Object { $_.Name -ne 'NetRepairToolkit.exe' } |
  Select-Object -First 1
if (-not $canonicalItem) { throw "Canonical toolkit EXE was not found in the workspace root." }
$canonical = [IO.Path]::GetFullPath($canonicalItem.FullName)
$rootPrefix = $RootFull + '\'
Get-ChildItem -LiteralPath $Root -Force -Recurse -File -Filter '*.exe' | ForEach-Object {
  $candidate = [IO.Path]::GetFullPath($_.FullName)
  if (-not $candidate.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to clean an EXE outside the workspace: $candidate"
  }
  if (-not $candidate.Equals($canonical, [StringComparison]::OrdinalIgnoreCase)) {
    Remove-Item -LiteralPath $candidate -Force -ErrorAction Stop
  }
}
Write-Host "Only retained toolkit EXE: $canonical"
