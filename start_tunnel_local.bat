@echo off
setlocal enabledelayedexpansion
title Cloudflare Named Tunnel (biarndalupa.my.id -> :8080)
cd /d "%~dp0"
if not exist "data" mkdir "data"

for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if "%%A"=="CLOUDFLARE_TUNNEL_TOKEN" set "CLOUDFLARE_TUNNEL_TOKEN=%%B"
)

if "%CLOUDFLARE_TUNNEL_TOKEN%"=="" (
    echo [ERROR] CLOUDFLARE_TUNNEL_TOKEN belum diisi di .env >> "data\cloudflared.log"
    exit /b 1
)

set "CF_EXE=C:\Program Files (x86)\cloudflared\cloudflared.exe"
if not exist "%CF_EXE%" set "CF_EXE=C:\Program Files\cloudflared\cloudflared.exe"
if not exist "%CF_EXE%" set "CF_EXE=cloudflared"

:loop
echo [%date% %time%] Menjalankan Cloudflare Named Tunnel (port 8080) ... > "data\cloudflared.log"
"%CF_EXE%" tunnel --no-autoupdate run --token "%CLOUDFLARE_TUNNEL_TOKEN%" >> "data\cloudflared.log" 2>&1
timeout /t 5 /nobreak >nul
goto loop
