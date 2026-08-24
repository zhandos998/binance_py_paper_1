@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Local Python environment was not found: .venv
    echo See README.md for installation instructions.
    pause
    exit /b 1
)

.venv\Scripts\python.exe trading_launcher.py
if errorlevel 1 pause
