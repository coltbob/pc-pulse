@echo off
cd /d "%~dp0"
rem "python --version" instead of "where python": new PCs have a Microsoft Store shortcut named python that
rem only opens the Store, and "where" counted it as installed.
python --version >nul 2>nul
if errorlevel 1 (
  echo PC Pulse needs Python, a free program from python.org. It is not on this PC yet.
  echo Press any key to install it now. It takes 1 to 2 minutes.
  pause >nul
  winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements
  rem the new install is not on this window's PATH yet: add its folders so the rest of this file can use it
  set "PATH=%LOCALAPPDATA%\Programs\Python\Python313;%LOCALAPPDATA%\Programs\Python\Python313\Scripts;%PATH%"
)
python --version >nul 2>nul
if errorlevel 1 (
  echo Python could not be installed automatically.
  echo Opening python.org: install Python from there, restart your PC, then double-click Start PC Pulse again.
  start "" https://www.python.org/downloads/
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
