adi@echo off
title Telegram AutoSender Bot (Local PC)
cd /d "%~dp0"
set PYTHONUNBUFFERED=1
set PYTHONIOENCODING=utf-8
if not exist "data" mkdir "data"
echo [%date% %time%] Menjalankan Telegram AutoSender Bot di PC Lokal... >> "data\bot_local.log"
:loop
".venv\Scripts\python.exe" -u bot.py >> "data\bot_local.log" 2>&1
echo [%date% %time%] Bot berhenti, restart otomatis dalam 5 detik... >> "data\bot_local.log"
timeout /t 5 /nobreak >nul
goto loop
