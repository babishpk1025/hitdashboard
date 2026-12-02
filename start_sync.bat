@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_sync.ps1" -Background -OpenDashboard %*
pause
