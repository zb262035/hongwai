@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0"

set "OUTPUT_MODE=visible"
if not "%~1"=="" (
    if /I "%~1"=="visible" (
        set "OUTPUT_MODE=visible"
    ) else if /I "%~1"=="off" (
        set "OUTPUT_MODE=off"
    ) else if /I "%~1"=="hidden" (
        set "OUTPUT_MODE=hidden"
    ) else (
        echo [错误] 无效参数，仅支持: visible ^(默认，接电视^) ^| off ^(仅浏览器预览^) ^| hidden
        pause
        exit /b 1
    )
)

set "PYTHON_EXE=C:\hongwai-next-tools\python-env\python.exe"
set "DIRECTOR_BIN=%~dp0director-runtime\target\release\hongwai-director.exe"
set "RUSTDESK_DLL=%~dp0rustdesk-p0\target\release\librustdesk.dll"
set "PROFILE_DIR=%~dp0data\field-rustdesk-profile"

if not exist "%PYTHON_EXE%" (
    echo [错误] 未找到隔离 Python: %PYTHON_EXE%
    pause
    exit /b 1
)
if not exist "%DIRECTOR_BIN%" (
    echo [错误] 未找到导播程序: %DIRECTOR_BIN%
    echo 请先在 director-runtime 目录执行 cargo build --release --bin hongwai-director --locked --offline
    pause
    exit /b 1
)
if not exist "%RUSTDESK_DLL%" (
    echo [错误] 未找到接收动态库: %RUSTDESK_DLL%
    pause
    exit /b 1
)
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

powershell.exe -NoLogo -NoProfile -Command "$c = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 35890 -State Listen -ErrorAction SilentlyContinue; if ($c) { exit 10 } else { exit 0 }"
if "%ERRORLEVEL%"=="10" (
    echo [提示] 导播服务已在运行中 ^(http://127.0.0.1:35890/director.html^)
    echo 如需重启，请先双击 stop-director.bat 停止后再启动。
    start "" "http://127.0.0.1:35890/director.html"
    pause
    exit /b 0
)

echo ============================================================
echo  Hongwai Director 一键启动 ^(输出窗口模式: %OUTPUT_MODE%^)
echo  导播台地址: http://127.0.0.1:35890/director.html
echo  提示: 启动成功后请复制下方打印的 operator_token 登录浏览器
echo        按 Ctrl+C 可停止服务，或双击 stop-director.bat 停止
echo ============================================================

start "" /B powershell.exe -NoLogo -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 40; $i++) { Start-Sleep -Milliseconds 500; try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:35890/health' -UseBasicParsing -TimeoutSec 1; if ($r.StatusCode -eq 200) { Start-Process 'http://127.0.0.1:35890/director.html'; break } } catch {} }"

"%PYTHON_EXE%" "%~dp0scripts\run_director_stack.py" --receiver-backend rustdesk --rustdesk-dll "%RUSTDESK_DLL%" --rustdesk-profile-dir "%PROFILE_DIR%" --output-windows %OUTPUT_MODE%
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" (
    echo [异常退出] 导播服务已退出，错误码: %EXIT_CODE%
    echo 请查看日志: %~dp0logs\director-stack\supervisor.log
) else (
    echo [已停止] 导播服务已正常关闭。
)
pause
exit /b %EXIT_CODE%
