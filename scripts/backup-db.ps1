# Online, consistent backup of the chat database using the project's own backup command (verified copy, never overwrites).
param([string]$Label = "manual")
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
Set-Location chat_manager
& $py -B -I -X utf8 app.py backup --label $Label
