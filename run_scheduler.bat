@echo off
rem Keeps the daily 15:55 IST scheduler running (no menu, no input).
cd /d "%~dp0"
".venv\Scripts\python.exe" app.py --schedule
pause
