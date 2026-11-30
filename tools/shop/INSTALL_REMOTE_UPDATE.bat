@echo off
rem Installs remote updates on the shop PC, once. See docs\REMOTE_UPDATE.md.
rem Run SHOP_UPDATE.bat first (it brings this file), then right-click this file: Run as administrator.
%SystemRoot%\System32\net.exe session >nul 2>&1
if errorlevel 1 (
    echo Right-click this file and choose "Run as administrator". Nothing was changed.
    pause
    exit /b 1
)
cd /d "%~dp0..\.."
if not exist ".venv\Scripts\python.exe" (
    echo .venv\Scripts\python.exe was not found. Run SHOP_UPDATE.bat in the feeder folder first. Nothing was changed.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" tools\shop\remote_agent.py --install
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (color 2F) else (color 4F & echo Take a photo of this whole window.)
pause
exit /b %RC%
