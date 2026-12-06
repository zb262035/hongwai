@echo off
timeout /t 15 /nobreak >nul
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" http://localhost:35789
exit /b 0