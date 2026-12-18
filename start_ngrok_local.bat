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

set "NGROK_EXE=%LOCALAPPDATA%\Microsoft\WinGet\Packages\Ngrok.Ngrok_Microsoft.Winget.Source_8wekyb3d8bbwe\ngrok.exe"
if not exist "%NGROK_EXE%" set "NGROK_EXE=%LOCALAPPDATA%\Microsoft\WinGet\Links\ngrok.exe"
if not exist "%NGROK_EXE%" set "NGROK_EXE=%~dp0bin\ngrok.exe"
if not exist "%NGROK_EXE%" set "NGROK_EXE=ngrok"

:loop
echo [%date% %time%] Menjalankan ngrok to https://%NGROK_DOMAIN% (port 8080) ... > "data\ngrok.log"
"%NGROK_EXE%" http --authtoken "%NGROK_AUTHTOKEN%" --domain="%NGROK_DOMAIN%" 8080 --log=stdout >> "data\ngrok.log" 2>&1
timeout /t 5 /nobreak >nul
goto loop
