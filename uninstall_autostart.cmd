@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "code=0"
if not exist ".venv\Scripts\python.exe" (
    echo Не найден .venv\Scripts\python.exe. Нельзя подтвердить остановку процессов.
    echo Автозагрузка НЕ удалена. Сначала восстановите окружение через setup.cmd.
    pause
    exit /b 1
)
.venv\Scripts\python.exe auto_update.py stop
if errorlevel 1 (
    echo Не удалось безопасно остановить auto-update. Удаление автозагрузки отменено.
    pause
    exit /b 1
)
.venv\Scripts\python.exe background_control.py stop
if errorlevel 1 (
    echo Не удалось безопасно остановить торговый фон. Удаление автозагрузки отменено.
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_autostart.ps1"
if errorlevel 1 set "code=1"
pause
exit /b %code%
