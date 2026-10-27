$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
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
New-Item -ItemType Directory -Force -Path (Join-Path $Root 'release') | Out-Null
& $py (Join-Path $Root 'copy_release.py')
Write-Host "exe: $exe"
