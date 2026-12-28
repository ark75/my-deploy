@echo off
setlocal EnableExtensions
set "INSTALL=%LOCALAPPDATA%\status-lights"
set "PY=%INSTALL%\status_lights.py"
set "PIDFILE=%INSTALL%\status-lights.pid"
set "LOG=%TEMP%\status-lights.log"
set "PYTHONW="
set "PYTHON=python"

if defined STATUS_LIGHTS_PYTHONW if exist "%STATUS_LIGHTS_PYTHONW%" set "PYTHONW=%STATUS_LIGHTS_PYTHONW%"
if not defined PYTHONW if exist "%LocalAppData%\Programs\Python\Python312\pythonw.exe" set "PYTHONW=%LocalAppData%\Programs\Python\Python312\pythonw.exe"
if not defined PYTHONW if exist "%LocalAppData%\Programs\Python\Python311\pythonw.exe" set "PYTHONW=%LocalAppData%\Programs\Python\Python311\pythonw.exe"
where pythonw >nul 2>&1
if not defined PYTHONW if not errorlevel 1 for /f "delims=" %%P in ('where pythonw') do if not defined PYTHONW set "PYTHONW=%%P"

where python >nul 2>&1
if errorlevel 1 (
  where py >nul 2>&1
  if errorlevel 1 (
    echo Python not found on PATH.
    exit /b 1
  )
  set "PYTHON=py -3"
)
if not defined PYTHONW set "PYTHONW=%PYTHON%"

if "%~1"=="" goto :start
if /I "%~1"=="start" goto :start
if /I "%~1"=="stop" goto :stop
if /I "%~1"=="restart" goto :restart
if /I "%~1"=="status" goto :status
if /I "%~1"=="help" goto :help
if /I "%~1"=="-h" goto :help
if /I "%~1"=="--help" goto :help
echo Unknown command: %~1
goto :help

:start
call :is_running
if not errorlevel 1 (
  echo already running pid %RUNNING_PID%
  exit /b 0
)
rem pythonw = no console; overlay has no tray / taskbar button
start "" "%PYTHONW%" "%PY%" ui
rem give UI a moment to write pid
ping -n 2 127.0.0.1 >nul
call :is_running
if not errorlevel 1 (
  echo started pid %RUNNING_PID%
  exit /b 0
)
echo started (pid file not ready yet; check %LOG%)
exit /b 0

:stop
rem Kill ALL overlay instances (PID file alone left orphans → stacked duplicates)
%PYTHON% "%PY%" stop
exit /b %ERRORLEVEL%

:restart
call :stop
ping -n 2 127.0.0.1 >nul
goto :start

:status
%PYTHON% "%PY%" status
exit /b %ERRORLEVEL%

:help
echo Usage: status-lights [start^|stop^|restart^|status^|help]
echo Install: %INSTALL%
echo Log:     %LOG%
exit /b 0

:is_running
set "RUNNING_PID="
if not exist "%PIDFILE%" exit /b 1
set /p RUNNING_PID=<"%PIDFILE%"
if not defined RUNNING_PID exit /b 1
tasklist /FI "PID eq %RUNNING_PID%" /NH 2>nul | find "%RUNNING_PID%" >nul
if errorlevel 1 (
  del /f /q "%PIDFILE%" >nul 2>&1
  set "RUNNING_PID="
  exit /b 1
)
exit /b 0
