# setup.ps1 - one-time setup for the Flight Deal Tracker (Windows PowerShell)
#   Right-click > "Run with PowerShell", or from a PowerShell prompt in this folder:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
param()

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "==> Creating virtual environment (venv)" -ForegroundColor Cyan
if (-not (Test-Path ".\venv\Scripts\python.exe")) { python -m venv venv }

Write-Host "==> Installing dependencies" -ForegroundColor Cyan
& .\venv\Scripts\python.exe -m pip install --upgrade pip
& .\venv\Scripts\python.exe -m pip install -r requirements.txt

Write-Host "==> Installing headless Chromium for Playwright" -ForegroundColor Cyan
& .\venv\Scripts\python.exe -m playwright install chromium

if (-not (Test-Path ".\.env")) { Copy-Item .\.env.example .\.env; Write-Host "==> Created .env from .env.example" }

Write-Host "==> Initialising SQLite database" -ForegroundColor Cyan
& .\venv\Scripts\python.exe database.py | Out-Null

Write-Host ""
Write-Host "Done. Start the UI with start_ui.bat and the worker with start_worker.bat" -ForegroundColor Green
Write-Host "To run the worker silently at log-on: powershell -ExecutionPolicy Bypass -File .\register_worker_task.ps1"
