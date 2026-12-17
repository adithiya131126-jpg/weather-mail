@echo off
rem Double-click launcher: creates .venv when missing, installs missing
rem packages, then runs app.py in automatic (no-input) mode.
rem Extra flags are passed through, for example:  run.bat --no-email
cd /d "%~dp0"
set "PY=python"
where python >nul 2>nul || set "PY=py"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 goto :failed
)

rem Install requirements.txt only when one of the packages is missing.
".venv\Scripts\python.exe" -c "import requests, dotenv, groq, apscheduler, tzdata" >nul 2>nul
if errorlevel 1 (
    echo Installing requirements ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :failed
)

echo Running app.py ...
echo.
".venv\Scripts\python.exe" app.py %*
echo.
pause
exit /b 0

:failed
echo.
echo Setup failed. Install Python 3.10 or newer and tick "Add Python to PATH",
echo check your internet connection, then run run.bat again.
pause
exit /b 1
