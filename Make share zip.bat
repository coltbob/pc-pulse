@echo off
cd /d "%~dp0"
python make_share_zip.py
explorer share
pause
