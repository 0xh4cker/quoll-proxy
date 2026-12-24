@echo off
rem First run installs everything into this folder. After that it just starts Quoll.
cd /d "%~dp0"
if exist .venv\ready goto run
py -3 -m venv .venv || python -m venv .venv || goto fail
.venv\Scripts\python -m pip install -r requirements.txt || goto fail
.venv\Scripts\python -m playwright install chromium || echo Chromium was not installed. Quoll will try Chrome or Edge instead.
type nul > .venv\ready
:run
.venv\Scripts\python -m quoll %*
if errorlevel 1 pause
exit /b
:fail
echo Setup failed. Install Python 3.11 or newer from python.org, then try again.
pause
