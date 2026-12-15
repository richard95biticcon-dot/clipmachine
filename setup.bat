@echo off
setlocal
cd /d "%~dp0"
title Clip Machine setup
echo.
echo  === Clip Machine setup ===
echo.

where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo  [!] ffmpeg is not installed yet.
  echo      Run this in PowerShell, then CLOSE this window and run setup.bat again:
  echo        winget install Gyan.FFmpeg
  echo.
  pause
  exit /b 1
)

set "PY="
py -3.13 --version >nul 2>nul && set "PY=py -3.13"
if not defined PY py -3.12 --version >nul 2>nul && set "PY=py -3.12"
if not defined PY py -3.14 --version >nul 2>nul && set "PY=py -3.14"
if not defined PY (
  echo  [!] Python is not installed yet.
  echo      Run this in PowerShell, then CLOSE this window and run setup.bat again:
  echo        winget install Python.Python.3.13
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo  Creating the Python environment...
  %PY% -m venv .venv
  if errorlevel 1 (
    echo  [!] Could not create the Python environment.
    pause
    exit /b 1
  )
)

echo  Installing packages - this takes a few minutes the first time...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt faster-whisper
if errorlevel 1 (
  echo.
  echo  [!] Package install failed. Copy the error text above and send it to Claude.
  pause
  exit /b 1
)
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

if not exist ".env" copy ".env.example" ".env" >nul

echo.
echo  === Setup done ===
echo  Notepad will now open your settings file.
echo  Paste your Claude API key right after  ANTHROPIC_API_KEY=  with no spaces, then Save and close Notepad.
echo.
pause
notepad ".env"
echo.
echo  Next: double-click start.bat
echo.
pause
