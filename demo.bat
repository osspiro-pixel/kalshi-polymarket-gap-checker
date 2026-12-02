@echo off
title Kalshi bot - replay of a real past session
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=py
"%PY%" -m pip install -q numpy tzdata
"%PY%" demo_replay.py %1
