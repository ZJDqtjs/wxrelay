@echo off
setlocal
cd /d "%~dp0"
if not exist exports mkdir exports
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0tray_app.py" %*
