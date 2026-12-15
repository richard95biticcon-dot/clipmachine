@echo off
setlocal
cd /d "%~dp0"
title Clip Machine update
echo  Getting the latest version...
git pull
if errorlevel 1 (
  echo  [!] git pull failed. Send the error above to Claude.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt faster-whisper
echo.
echo  Updated. Double-click start.bat
pause
