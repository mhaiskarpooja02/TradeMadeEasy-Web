
@echo off
setlocal

cd /d "%~dp0"

if not exist logs mkdir logs

for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "STAMP=%%i"

set "LOG_FILE=%CD%\logs\server_%STAMP%.log"

echo ==================================================
echo TradeMadeEasy - Starting Web Application
echo Log file: %LOG_FILE%
echo ==================================================

py -m uvicorn web.main:app --host 127.0.0.1 --port 8000 --access-log --log-level info 2>&1 | powershell -NoProfile -Command "$input | Tee-Object -FilePath '%LOG_FILE%'"

echo.
echo Server stopped. Check the log file if errors occurred.
echo %LOG_FILE%

pause
