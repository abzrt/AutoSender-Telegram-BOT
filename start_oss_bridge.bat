@echo off
title OSS Incident Local Bridge (IP Indonesia)
cd /d "%~dp0"
echo Menjalankan OSS Incident Local Bridge (IP Indonesia)...
railway.cmd run -p 8e56ab66-6bb9-4779-932f-d0569c5c8306 -e 0fa94c2f-1b4c-4633-b17a-b7343359e54e -s 08a81b08-6e1f-432d-a786-7e26ec1ee246 -- .venv\Scripts\python.exe oss_bridge.py
pause
