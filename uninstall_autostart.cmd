@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "code=0"
if exist ".venv\Scripts\python.exe" (
    .venv\Scripts\python.exe background_control.py stop
    if errorlevel 1 set "code=1"
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_autostart.ps1"
if errorlevel 1 set "code=1"
pause
exit /b %code%
