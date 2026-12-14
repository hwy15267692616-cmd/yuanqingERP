@echo off
cd /d "%~dp0"

set "ERP_ROOT=%~dp0"
set "ERP_DATA_DIR=%ERP_ROOT%data"
set "ERP_WEB_DIR=%ERP_ROOT%web"
set "PYTHONIOENCODING=utf-8"

if not exist "%ERP_DATA_DIR%" mkdir "%ERP_DATA_DIR%"

"%ERP_ROOT%runtime\pythonw.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8010 --no-use-colors >> "%ERP_DATA_DIR%\server.log" 2>&1