@echo off
chcp 65001 >nul
setlocal
REM ============================================================
REM 生成局域网自签证书 (mkcert, 含 SAN: 域名/localhost/127.0.0.1/局域网IP)
REM 依赖: mkcert — https://github.com/FiloSottile/mkcert/releases
REM       下载 mkcert.exe 放入 PATH (或本目录) 后再运行本脚本
REM 产物: deploy\certs\cert.pem + key.pem (交给 nginx 用)
REM 注意: mkcert -install 会弹窗询问是否信任本地CA_root, 请点"是"
REM ============================================================

where mkcert >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 mkcert。请从 https://github.com/FiloSottile/mkcert/releases
    echo        下载 mkcert.exe, 放入 PATH 或 scripts\ 目录后重试。
    exit /b 1
)

set "CERT_DIR=%~dp0..\deploy\certs"
if not exist "%CERT_DIR%" mkdir "%CERT_DIR%"

REM 取本机局域网 IPv4 (排除回环/链路本地), 失败则不加入 SAN
set "LAN_IP="
for /f %%a in ('powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.IPAddress -notlike ''127.*'' -and $_.IPAddress -notlike ''169.254.*'' -and $_.PrefixOrigin -ne ''WellKnown''} | Select-Object -First 1).IPAddress"') do set "LAN_IP=%%a"

echo [1/3] 安装 mkcert 本地CA到系统信任 (弹窗请点"是")...
call mkcert -install
if errorlevel 1 exit /b 1

echo [2/3] 生成证书 (SAN: ywjhongwai.com localhost 127.0.0.1 %LAN_IP%)...
if defined LAN_IP (
    call mkcert -cert-file "%CERT_DIR%\cert.pem" -key-file "%CERT_DIR%\key.pem" ywjhongwai.com localhost 127.0.0.1 %LAN_IP%
) else (
    call mkcert -cert-file "%CERT_DIR%\cert.pem" -key-file "%CERT_DIR%\key.pem" ywjhongwai.com localhost 127.0.0.1
)
if errorlevel 1 exit /b 1

echo [3/3] 完成:
echo     %CERT_DIR%\cert.pem
echo     %CERT_DIR%\key.pem
echo.
echo 下一步: 把两个 pem 复制到 nginx.exe 同级的 certs\ 目录 (见 deploy\README.md)。
echo 其他设备要消除浏览器警告: 把本机 "%%LOCALAPPDATA%%\mkcert\rootCA.pem"
echo 拷过去, 管理员运行: certutil -addstore -f Root rootCA.pem
endlocal
