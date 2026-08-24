@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Не найдено локальное окружение Python. Сначала запустите setup.cmd.
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_autostart.ps1" -ProjectPath "%~dp0."
if errorlevel 1 (
    echo Не удалось установить автозапуск.
    pause
    exit /b 1
)
.venv\Scripts\python.exe background_control.py start
set "code=%errorlevel%"
if not "%code%"=="0" echo Автозапуск установлен, но фоновая программа сейчас не запустилась. Проверьте logs\background.log.
pause
exit /b %code%
