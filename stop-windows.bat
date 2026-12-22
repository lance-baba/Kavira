@echo off
rem =====================================================================
rem  Kavira  --  Windows stop script
rem
rem  Stops a server started by the no-console launcher (which has no
rem  window to close). It reads kavira.pid (written by app\launcher.py)
rem  and first asks the service to shut down gracefully via
rem  /api/system/shutdown -- that runs a WAL checkpoint before exiting.
rem  Never force-stop an active writer on timeout.
rem
rem  Keep this file ASCII-only.
rem =====================================================================
chcp 65001 > nul
setlocal enableextensions
cd /d "%~dp0"
set "PIDFILE=%~dp0kavira.pid"

if not exist "%PIDFILE%" goto :none

set "WPID="
set "WPORT="
set /p WPID=<"%PIDFILE%"
for /f "usebackq skip=1 delims=" %%L in ("%PIDFILE%") do if not defined WPORT set "WPORT=%%L"

if not defined WPID goto :bad
if "%WPID%"=="" goto :bad
if defined WPORT if not "%WPORT%"=="0" goto :try_api
goto :wait_failed

:try_api
echo [Kavira] Waiting for pending writes. Do not unplug the drive.
curl -fsS --noproxy "*" -m 120 -X POST -H "Content-Type: application/json" -d "{}" "http://127.0.0.1:%WPORT%/api/system/shutdown" >nul
if errorlevel 1 goto :wait_failed
for /l %%I in (1,1,30) do (
    if not exist "%PIDFILE%" goto :end_ok
    ping -n 2 127.0.0.1 >nul 2>nul
)
:wait_failed
echo [Kavira] Shutdown not confirmed. Do not unplug. Check Kavira and retry.
pause
endlocal & exit /b 1

:none
echo [Kavira] no kavira.pid found - the server does not appear to be running.
echo            (If it is running, close it from the app: top-right "safe exit".)
goto :end_pause

:bad
echo [Kavira] kavira.pid is malformed - removing it.
del /q "%PIDFILE%" >nul 2>nul
goto :end_pause

:end_ok
echo [Kavira] Library closed. Wait for Windows to eject the drive safely.
goto :end_pause

:end_pause
pause
endlocal & exit /b 0
