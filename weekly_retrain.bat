@echo off
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=py
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%i
echo [weekly] %TODAY% start > weekly_log.txt
"%PY%" -m pip install -q requests aiohttp cryptography numpy tzdata >> weekly_log.txt 2>&1
"%PY%" -u daily_backtest.py --days 365 >> weekly_log.txt 2>&1
"%PY%" -u retrain_model.py >> weekly_log.txt 2>&1
if exist daily_report.md copy /y daily_report.md "reports\daily_report_%TODAY%.md" >nul
if exist daily_bets.csv copy /y daily_bets.csv "reports\daily_bets_%TODAY%.csv" >nul
echo [done] %TODAY% exit code %ERRORLEVEL% >> weekly_log.txt
