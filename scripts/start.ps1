# Manual start only (no autostart, no scheduled task). Serves http://127.0.0.1:18100/strata/ on loopback.
param([int]$Port = 18100, [string]$Upstream = "http://127.0.0.1:18090")
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
Set-Location chat_manager
& $py -I app.py serve --port $Port --upstream $Upstream
