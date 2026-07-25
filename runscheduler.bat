@echo off
REM run_scheduler.bat
REM Wrapper so Task Scheduler has a correct working directory and a place
REM to send stdout/stderr -- Task Scheduler actions don't support shell
REM redirection directly, and scheduler.py's logger writes to stdout, which
REM otherwise goes nowhere when there's no console attached.

setlocal

REM --- adjust these two paths for your machine ---
set "PROJECT_DIR=E:\Coding\JobUpdater"
set "PLAYWRIGHT_BROWSERS_PATH=E:\playwright-browsers"

cd /d "%PROJECT_DIR%"
if not exist "logs" mkdir "logs"

REM If you use a virtualenv, uncomment the next line and adjust the path:
REM call "%PROJECT_DIR%\venv\Scripts\activate.bat"

python -m app.scheduler >> "%PROJECT_DIR%\logs\scheduler.log" 2>&1