@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Local Python environment was not found. Run setup.cmd first.
    pause
    exit /b 1
)
.venv\Scripts\python.exe trading_bot.py --once
pause
