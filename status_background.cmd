@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" exit /b 1
.venv\Scripts\python.exe background_control.py status
set "code=%errorlevel%"
pause
exit /b %code%
