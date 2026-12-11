@echo off
rem FEEDER_LOCAL_CHECK.bat - checks the whole feeder on this laptop: real Tally -> the real feeder -> a throw-away website, then compares the numbers.
rem Double-click it from the repo folder (or run it from tools\dev). It needs no .env edit and sends nothing to any real website.
rem Tally Prime must be open with the company loaded and its HTTP server on (port 9000). It takes about 8 minutes.
if exist "%~dp0feeder.py" (cd /d "%~dp0") else (cd /d "%~dp0..\..")
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv\Scripts\python.exe was not found in %CD%
    goto :end
)
if not exist "tools\dev\feeder_local_check.py" (
    echo [ERROR] tools\dev\feeder_local_check.py was not found in %CD%
    goto :end
)
.venv\Scripts\python.exe tools\dev\feeder_local_check.py %*
:end
echo.
pause
