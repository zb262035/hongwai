@echo off
cd /d "%~dp0"
echo Development copy: %CD%
python -m app.main
