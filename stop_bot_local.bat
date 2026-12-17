@echo off
title Stop Telegram AutoSender Bot (Local PC)
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*bot.py*' -or $_.CommandLine -like '*start_bot_local.bat*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Bot lokal dihentikan.
pause
