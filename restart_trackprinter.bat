@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Track Printer
echo Stopping old Track Printer on port 2019...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":2019 .*LISTENING"') do taskkill /PID %%p /F >nul 2>&1
set PYTHONIOENCODING=utf-8
echo ==== %date% %time% start ==== >> app.log
echo Track Printer is running. Output and errors go to: %~dp0app.log
echo Open http://127.0.0.1:2019  -  close this window to stop it.
python3 -u app.py >> app.log 2>&1
echo Track Printer stopped. See app.log
pause
