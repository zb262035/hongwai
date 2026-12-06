@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
call "%~dp0start-director.bat" off
exit /b %ERRORLEVEL%
