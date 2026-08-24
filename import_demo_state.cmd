@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Сначала выполните setup.cmd.
    pause
    exit /b 1
)
set "package=%~1"
if not defined package (
    echo Вставьте полный путь к папке migration package и нажмите Enter:
    set /p "package=> "
)
.venv\Scripts\python.exe import_demo_state.py "%package%"
set "code=%errorlevel%"
pause
exit /b %code%
