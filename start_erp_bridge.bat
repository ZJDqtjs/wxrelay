@echo off
setlocal
cd /d "%~dp0"
if not exist exports mkdir exports
"%~dp0.venv\Scripts\python.exe" -u "%~dp0erp_bridge.py" >> "%~dp0exports\erp_bridge.log" 2>&1
