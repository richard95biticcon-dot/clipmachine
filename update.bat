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
echo  Updating yt-dlp - YouTube changes often, new versions fix it...
".venv\Scripts\python.exe" -m pip install -U "yt-dlp[default,curl-cffi]"

where deno >nul 2>nul
if errorlevel 1 (
  echo  Installing Deno - YouTube downloads need it...
  winget install --id DenoLand.Deno -e --accept-source-agreements --accept-package-agreements
  if errorlevel 1 (
    echo  [!] Could not install Deno automatically. Run this in PowerShell, then reopen this window:
    echo        winget install DenoLand.Deno
  )
)

echo.
echo  Updated. Double-click start.bat
pause
