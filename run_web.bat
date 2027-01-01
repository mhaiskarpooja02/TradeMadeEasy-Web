```bat
@echo off
setlocal

cd /d "%~dp0"

REM Get today's date using Windows local time
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "LOG_DATE=%%i"

REM Create date-wise log directory
set "DAILY_LOG_DIR=%CD%\logs\%LOG_DATE%"

if not exist "%DAILY_LOG_DIR%" mkdir "%DAILY_LOG_DIR%"

REM Centralized daily server log
set "LOG_FILE=%DAILY_LOG_DIR%\server.log"

echo ==================================================
echo TradeMadeEasy - Starting Web Application
echo Date: %LOG_DATE%
echo Server Log: %LOG_FILE%
echo ==================================================

REM Append Uvicorn console output to today's server.log
py -m uvicorn web.main:app --host 127.0.0.1 --port 8000 --access-log --log-level info 2>&1 | powershell -NoProfile -Command "$input | Tee-Object -FilePath '%LOG_FILE%' -Append"

echo.
echo Server stopped. Check the log file if errors occurred.
echo %LOG_FILE%

pause
```