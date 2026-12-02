@echo off
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=py
"%PY%" -m pip install -q aiohttp cryptography
"%PY%" -m bot.connect_wallet
pause
