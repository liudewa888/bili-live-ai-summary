@echo off
chcp 65001 >nul
cd /d "%~dp0"
if "%~1"=="" (
  echo Usage: drag a video file onto this bat, or: transcribe.bat "BV1xxxxxxxxx"
  pause
  exit /b 1
)
".venv\Scripts\bili-live-ai-summary.exe" tx "%~1"
pause
