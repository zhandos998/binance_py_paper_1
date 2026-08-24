@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto install

where py >nul 2>nul
if errorlevel 1 goto use_python
py -3.12 -m venv .venv
if not errorlevel 1 goto install

:use_python
python -m venv .venv
if errorlevel 1 goto failed

:install
.venv\Scripts\python.exe -m pip install --disable-pip-version-check --progress-bar off -r requirements-lock.txt
if errorlevel 1 goto failed
echo.
echo Setup complete. Run start_trading.cmd
pause
exit /b 0

:failed
echo.
echo Setup failed. Install Python 3.12 for the current Windows user and try again.
pause
exit /b 1
