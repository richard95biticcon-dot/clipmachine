@echo off
setlocal
cd /d "%~dp0"
title Clip Machine
if not exist ".venv\Scripts\python.exe" (
  echo  Run setup.bat first.
  pause
  exit /b 1
)
echo.
echo  Clip Machine is starting at http://127.0.0.1:8000
echo  Keep this window open while you use it.
echo  To stop it: click this window and press Ctrl+C - this also stops any live recordings cleanly.
echo.
rem Started by Windows at log-in (Start with Windows): no browser tab
if /i not "%~1"=="/boot" start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 5; Start-Process 'http://127.0.0.1:8000'"
".venv\Scripts\python.exe" -m clipmachine serve
echo.
echo  Clip Machine stopped.
pause
