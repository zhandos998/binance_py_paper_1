@echo off
setlocal
cd /d "%~dp0"
if not exist ".env" copy ".env.example" ".env"
echo Use only Binance Demo keys. Never paste a secret into chat.
echo Restart start_trading.cmd after saving changes.
notepad ".env"
