@echo off
cd /d C:\Project\TradeMadeEasy_Web

if not exist testlog mkdir testlog

python testpy\run_all_checks.py > testlog\run_all_checks.txt 2>&1

notepad testlog\run_all_checks.txt