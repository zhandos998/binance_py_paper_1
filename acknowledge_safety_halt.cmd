@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ВНИМАНИЕ: используйте это только после ручной сверки позиций, SL и TP в Binance Demo.
set /p "answer=Введите I_CHECKED_DEMO для снятия блокировки: "
if /I not "%answer%"=="I_CHECKED_DEMO" (
    echo Отменено. Блокировка сохранена.
    pause
    exit /b 1
)
.venv\Scripts\python.exe background_control.py acknowledge-safety
set "code=%errorlevel%"
pause
exit /b %code%
