@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" exit /b 1
.venv\Scripts\python.exe background_control.py open
set "code=%errorlevel%"
if not "%code%"=="0" pause
exit /b %code%
