# nginx 域名入口 + 局域网自签 SSL 部署说明

目标拓扑（hosts 已把 `ywjhongwai.com` 指向本机）：

```
浏览器 ──https──> nginx :80(301→443) / :443
                    └─proxy──> 应用 127.0.0.1:35789   (主界面 / /sd / /api / /ws / /static)
兜底: nginx 挂掉时, 局域网仍可直连 http://<IP>:35789 与 http://<IP>:35788
```

## 一、生成证书（一次）

1. 下载 [mkcert](https://github.com/FiloSottile/mkcert/releases) 的 `mkcert.exe`，放入 PATH 或 `scripts\`；
2. 运行 `scripts\gen-cert.bat`（弹窗信任本地 CA 时点"是"）；
3. 产物：`deploy\certs\cert.pem` + `key.pem`（含 SAN：域名 / localhost / 127.0.0.1 / 本机局域网 IP）。

**其他设备消除浏览器警告**（每台客户端一次）：把生成机 `%LOCALAPPDATA%\mkcert\rootCA.pem`
拷过去，管理员运行 `certutil -addstore -f Root rootCA.pem`（或双击 → 安装到"受信任的根证书颁发机构"）。

## 二、安装 nginx（一次）

1. 下载 [nginx/Windows](https://nginx.org/en/download.html) 稳定版 zip，解压到任意目录（下称 `<nginx>`）；
2. `<nginx>` 下新建 `certs\`，把 `deploy\certs\` 的两个 pem 复制进去；
3. 用 `deploy\nginx-hongwai.conf` 覆盖 `<nginx>\conf\nginx.conf`。

## 三、启动与验证

```cmd
cd /d <nginx>          start nginx          REM 首次/每次开机
tasklist /fi "imagename eq nginx"           REM 确认两个进程
nginx -s stop                               REM 停止
```

应用照常 `python -m app.main`（`DOMAIN_HTTP_PORT=0`，80 已让给 nginx）。启动顺序不限。

验证清单：

| 检查 | 期望 |
|------|------|
| `http://ywjhongwai.com/` | 301 跳到 https |
| `https://ywjhongwai.com/` | 锁标志 + 主界面 |
| `https://ywjhongwai.com/sd` | 手动保底页 |
| 主界面浏览器录音 / 声纹注册 | 正常（https 安全上下文生效）|
| `/log_monitor.html` 实时日志 | 有输出（WS 经 nginx 正常）|
| 网页麦克风权限弹窗 | 首次允许后不再询问 |

## 四、开机自启（可选）

用 NSSM 把 nginx 和应用都注册为服务（见 `docs/deployment.md` 第六节），或把
`start nginx` 加进启动项。**注意**：两者都开机自启时无先后要求——应用不占 80，
nginx 起来即可用；nginx 未起时直连 `:35789` 兜底。

## 五、常见问题

- **443 被占**：`netstat -ano | findstr :443` 查占用（常见：VMware 共享、IIS）；
- **换域名**：改 hosts、重新 gen-cert（脚本里域名写死为 ywjhongwai.com）、改 conf 里两处 server_name；
- **演示页接入**：主界面"接入演示页"的代码片段已动态跟随当前协议/域名，https 下复制出来的就是 https 地址。
