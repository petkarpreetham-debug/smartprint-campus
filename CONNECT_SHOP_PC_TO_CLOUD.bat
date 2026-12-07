@echo off
title SmartPrint - Connect Shop PC to Permanent 24/7 Cloud Link
cd /d "%~dp0app"
set /p CLOUD_URL=Paste your permanent Render URL (example https://smartprint-campus.onrender.com): 
set /p PC_NAME=Enter Workstation Name (PC-1 or PC-2): 
start "" "%CLOUD_URL%/shopkeeper"
set AGENT_ID=%PC_NAME%
set SMARTPRINT_API_BASE=%CLOUD_URL%
set ENABLE_REAL_WINDOWS_PRINT=1
where py >nul 2>nul && (py agent.py & goto end)
python agent.py
:end
pause
