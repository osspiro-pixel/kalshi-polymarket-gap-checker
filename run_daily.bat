@echo off
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=py
echo [setup] installing packages... > daily_log.txt
"%PY%" -m pip install -q requests aiohttp cryptography numpy >> daily_log.txt 2>&1
echo [setup] running sim >> daily_log.txt
"%PY%" -u daily.py --days 365 >> daily_log.txt 2>&1
echo [done] exit code %ERRORLEVEL% >> daily_log.txt
