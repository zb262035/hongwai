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
if exist "%~dp0python-env\python.exe" set "PYTHON_EXE=%~dp0python-env\python.exe"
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

powershell.exe -NoLogo -NoProfile -Command "$a=Get-NetTCPConnection -LocalPort 35890 -State Listen -ErrorAction SilentlyContinue; $b=Get-NetTCPConnection -LocalPort 35889 -State Listen -ErrorAction SilentlyContinue; if ($a -and $b) {exit 10}; if ($a -or $b) {exit 11}; exit 0"
if "%ERRORLEVEL%"=="11" (
    echo [错误] 35890/35889 仅一个端口正在监听，服务异常或端口冲突。请先执行 stop-director.bat 或检查占用进程。
    pause
    exit /b 1
)
if "%ERRORLEVEL%"=="10" (
    echo [提示] 一体台已在运行中 ^(http://127.0.0.1:35890/director.html^)
    echo 语音/声纹/联动配置台: http://127.0.0.1:35889/
    echo 配置绑定后，请在 director.html 点击 布防 ARM
    echo 如需重启，请先双击 stop-director.bat 停止后再启动。
    start "" "http://127.0.0.1:35889/"
    pause
    exit /b 0
)

echo ============================================================
echo  Hongwai Director 一键启动 ^(输出窗口模式: %OUTPUT_MODE%^)
echo  导播台地址: http://127.0.0.1:35890/director.html
echo  语音/声纹/联动配置台: http://127.0.0.1:35889/
echo  配置绑定后，请在 director.html 点击 布防 ARM
echo        按 Ctrl+C 可停止服务，或双击 stop-director.bat 停止
echo ============================================================
if exist "%~dp0desktop-shell\publish\HongwaiStudio.exe" echo 也可以直接双击 desktop-shell\publish\HongwaiStudio.exe 无黑框运行。
if exist "%~dp0HongwaiStudio.exe" echo 也可以直接双击 HongwaiStudio.exe 无黑框运行。

start "" /B powershell.exe -NoLogo -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 120; $i++) { Start-Sleep -Milliseconds 500; $a=Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 35890 -State Listen -ErrorAction SilentlyContinue; $b=$false; try { $b=(Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:35889/auth' -TimeoutSec 1).StatusCode -eq 200 } catch {}; if ($a -and $b) { Start-Process 'http://127.0.0.1:35889/'; break } }"

"%PYTHON_EXE%" "%~dp0scripts\run_director_stack.py" --receiver-backend rustdesk --rustdesk-dll "%RUSTDESK_DLL%" --rustdesk-profile-dir "%PROFILE_DIR%" --output-windows %OUTPUT_MODE% --python-exe "%PYTHON_EXE%" --preload-models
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
