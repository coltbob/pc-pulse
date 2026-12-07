@echo off
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed yet.
  echo Get it from python.org, tick Add python.exe to PATH on the first screen, then double-click this file again.
  pause
  exit /b
)
echo Installing PC Pulse requirements, this can take a minute the first time...
python -m pip install -q -r requirements.txt
if errorlevel 1 (
  echo Install failed. Take a photo or copy the message above and send it to Claude.
  pause
  exit /b
)
start "" pythonw app.py
