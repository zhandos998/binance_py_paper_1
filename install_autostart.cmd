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
echo Сначала updater проверит Git, затем сам запустит worker и дашборд.
echo Первая полная проверка с установкой зависимостей может занять несколько минут.
echo Дождитесь HEALTHY в status_update.cmd, затем проверьте status_background.cmd.
set "code=0"
pause
exit /b %code%
