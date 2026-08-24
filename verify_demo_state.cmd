@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Сначала выполните setup.cmd.
    pause
    exit /b 1
)
.venv\Scripts\python.exe verify_demo_state.py
set "code=%errorlevel%"
pause
exit /b %code%
