@echo off
chcp 65001 >nul
cd /d "%~dp0"
set B2T_WEB_UI=1
echo Starting bili-live-ai-summary web UI at http://127.0.0.1:7070
".venv\Scripts\bili-live-ai-summary.exe" ui --host 127.0.0.1 --port 7070
pause
