@echo off
REM Starts the background price-check worker (keep this window open, or use Task Scheduler)
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" (
  echo Virtual environment not found. Run setup.ps1 first.
  pause
  exit /b 1
)
title Flight Deal Tracker - Worker
"venv\Scripts\python.exe" worker.py
pause
