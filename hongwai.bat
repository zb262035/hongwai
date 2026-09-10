@echo off
timeout /t 10 /nobreak >nul
cd /d C:\hongwai
call "C:\Users\admin\AppData\Local\miniforge3\Scripts\activate.bat" hongwai
python -m app.main > C:\hongwai\app.log 2>&1