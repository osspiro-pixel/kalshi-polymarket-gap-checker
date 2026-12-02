@echo off
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=py
"%PY%" -m pip install -q aiohttp cryptography tzdata > bot\logs\daily_live_log.txt 2>&1
"%PY%" -u -m bot.daily_live >> bot\logs\daily_live_log.txt 2>&1
