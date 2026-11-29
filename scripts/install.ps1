# Fresh Windows install (no network, no packages): creates a venv and runs the tests on scratch data.
# Usage (PowerShell, from the repo root):  .\scripts\install.ps1
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not (Test-Path .venv)) { python -m venv .venv }
$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
& $py -c "import sys,sqlite3; assert sys.version_info>=(3,11), 'Python 3.11+ required'; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)'); print('python', sys.version.split()[0], 'sqlite', sqlite3.sqlite_version, 'FTS5 ok')"
Push-Location chat_manager
& $py -B -I -X utf8 -W ignore -m unittest discover -s tests
Pop-Location
Write-Host "Install OK. Next: set a password once:  .\.venv\Scripts\python.exe -I chat_manager\app.py set-password"
Write-Host "Create api_key_view_command_for_me.txt from api_key_view_command_for_me.txt.example (kept local, git-ignored)."
