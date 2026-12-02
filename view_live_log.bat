@echo off
title Kalshi bot - live log
cd /d "%~dp0"
echo Live log of the daily bot (dry run). Close this window any time - the bot keeps running.
echo.
powershell -NoProfile -Command "Get-Content bot\logs\daily_live_log.txt -Tail 25 -Wait"
