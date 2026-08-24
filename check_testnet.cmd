@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Local Python environment was not found. Run setup.cmd first.
    pause
    exit /b 1
)
.venv\Scripts\python.exe testnet_preflight.py
set "code=%errorlevel%"
pause
exit /b %code%
