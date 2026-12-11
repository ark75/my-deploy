@echo off
setlocal
set "DIR=%LOCALAPPDATA%\status-lights"
set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%DIR%\status_lights.py" %*