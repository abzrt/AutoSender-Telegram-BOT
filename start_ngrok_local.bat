@echo off
setlocal enabledelayedexpansion
title ngrok Static Tunnel (Telegram AutoSender :8080)
cd /d "%~dp0"
if not exist "data" mkdir "data"

for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if "%%A"=="NGROK_AUTHTOKEN" set "NGROK_AUTHTOKEN=%%B"
    if "%%A"=="NGROK_DOMAIN" set "NGROK_DOMAIN=%%B"
)

if "%NGROK_AUTHTOKEN%"=="" (
    echo [ERROR] NGROK_AUTHTOKEN belum diisi di .env >> "data\ngrok.log"
    exit /b 1
)
if "%NGROK_DOMAIN%"=="" (
    echo [ERROR] NGROK_DOMAIN belum diisi di .env >> "data\ngrok.log"
    exit /b 1
)

:loop
echo [%date% %time%] Menjalankan ngrok -> https://%NGROK_DOMAIN% (port 8080) ... > "data\ngrok.log"
"bin\ngrok.exe" http --authtoken "%NGROK_AUTHTOKEN%" --url="https://%NGROK_DOMAIN%" 8080 --log=stdout >> "data\ngrok.log" 2>&1
timeout /t 5 /nobreak >nul
goto loop
