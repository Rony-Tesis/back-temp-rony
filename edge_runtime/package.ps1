param()
$ErrorActionPreference = 'Stop'
$workspaceRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$yolo = Join-Path $workspaceRoot 'rony-yolo-isaac'
& (Join-Path $yolo '.venv/Scripts/python.exe') (Join-Path $PSScriptRoot 'package_edge.py') --config (Join-Path $yolo 'config.local.json')
if ($LASTEXITCODE -ne 0) { throw 'Could not package autonomous runtime.' }
