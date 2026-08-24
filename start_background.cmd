@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Не найдено локальное окружение Python. Сначала запустите setup.cmd.
    pause
    exit /b 1
)
.venv\Scripts\python.exe background_control.py start
set "code=%errorlevel%"
pause
exit /b %code%
