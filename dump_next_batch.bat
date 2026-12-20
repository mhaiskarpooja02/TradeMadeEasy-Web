@echo off
cd /d C:\Project\TradeMadeEasy_Web

if not exist testlog mkdir testlog

set "OUT=testlog\next_batch_code.txt"
if exist "%OUT%" del "%OUT%"

for %%F in (
core\trailing_stop_manager.py
core\trade_monitor.py
repositories\trade_repository.py
config\trading_config.py
testpy\run_all_checks.py
) do (
    echo.>>"%OUT%"
    echo ========== %%F ==========>>"%OUT%"
    type "%%F">>"%OUT%"
    echo.>>"%OUT%"
)

notepad "%OUT%"