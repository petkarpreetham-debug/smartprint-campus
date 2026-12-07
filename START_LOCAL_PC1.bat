@echo off
title SmartPrint Ultimate - PC 1 (Server + Auto Printer)
cd /d "%~dp0app"
echo Starting PC-1 Direct Print Agent...
start "SmartPrint Direct Printer PC-1" cmd /k "set AGENT_ID=PC-1&& set SMARTPRINT_API_BASE=http://localhost:8000&& set ENABLE_REAL_WINDOWS_PRINT=1&& (where py >nul 2>nul && py agent.py || python agent.py)"
echo Starting SmartPrint Ultimate Server (Zero installs needed)...
where py >nul 2>nul && (py server.py & goto end)
python server.py
:end
pause
