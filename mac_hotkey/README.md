# Hongwai Mac Hotkey — macOS 快捷键手动控制客户端

语音控制红外发射系统的 macOS 手动保底程序：菜单栏常驻 + **全局快捷键**，通过 HTTP 调用
Windows 侧的 FastAPI 服务（35789 / 35788，同一服务数据互通），实现快捷键发射红外、翻页 PPT。
语音识别失效时，在 Mac 上按快捷键即可兜底。

## 构建与运行（在 Mac 上）

需要 macOS 12+ 和 Xcode Command Line Tools（`xcode-select --install`）。

```bash
cd mac_hotkey
swift build -c release
.build/release/MacHotkey
```

运行后菜单栏出现 **IR** 图标（纯菜单栏应用，不占 Dock）。

## 局域网部署（Mac 是局域网内的设备）

Mac 与 Windows 服务在同一局域网，Mac 端通过 Windows 的局域网 IP 访问：

1. **Windows 侧启动服务**：`python -m app.main`（主服务 35789 已监听 `0.0.0.0`，
   局域网可达；35788 手动控制台同）。
2. **查 Windows 的 IP**：Windows 上运行 `ipconfig`，取 IPv4 地址（如 `192.168.1.100`）。
3. **放行防火墙**（管理员 PowerShell/CMD，一次性）：

   ```bat
   netsh advfirewall firewall add rule name="hongwai 35789" dir=in action=allow protocol=TCP localport=35789
   ```

4. **Mac 侧**：首次启动程序会自动弹出「服务器地址」设置框，填
   `http://192.168.1.100:35789`（35788/35789 同一服务，任填其一）。
   地址与所选用户保存在 UserDefaults，重启保持；之后可在菜单里随时改。

> 若局域网走了 nginx + 自签 HTTPS（443），Mac 程序的 TLS 校验会拒绝自签证书。
> 简单起见 Mac 端直连 `http://IP:35789`；或把 mkcert 根 CA 导入 Mac 钥匙串并设为信任。

开机自启：系统设置 → 通用 → 登录项，把 `.build/release/MacHotkey` 加入即可。

## 快捷键（全局，任何应用前台时都生效）

| 快捷键 | 动作 |
|---|---|
| `⌘⌥←` / `⌘⌥→` | PPT 上一页 / 下一页 |
| `⌘⌥1` … `⌘⌥9` | 发射当前用户第 1–9 个红外指令（按提示词名称排序，编号见菜单） |
| `⌘⌥R` | 刷新用户/指令列表 |

发射结果通过菜单栏图标反馈：短暂显示 `✅`（成功）/ `❌`（失败，并 beep）。

## 菜单栏菜单

- 状态行：服务器连通性、当前用户、指令条数
- **用户**：切换用户（等价于网页手动控制台的选用户，替代声纹识别）
- **红外指令**：当前用户全部绑定提示词，点击即发射（超过 9 条的只能点击，无快捷键槽位）
- PPT 翻页 / 刷新 / 设置服务器地址 / 打开网页控制台

数据在每次打开菜单和每 30 秒自动同步，与 35789 主控台保持一致（同一后端）。

## 使用的后端接口

| 接口 | 用途 |
|---|---|
| `GET /api/users` | 用户列表 |
| `GET /api/ir_codes/<user>` | 提示词 → 红外码映射 |
| `POST /api/test_ir` `{"ir_code": hex}` | 发射红外 |
| `POST /api/ppt/next_step` / `prev_step` | PPT 翻页 |

## 注意事项

- **Windows 侧防火墙**需放行 35789（或 35788）入站，Mac 才能访问；服务用
  `python -m app.main` 启动。
- 全局快捷键用 Carbon `RegisterEventHotKey` 实现，**无需**辅助功能/输入监控权限。
- 快捷键与其它应用冲突时不生效（注册失败静默跳过），可退出占用方或改键。
- 红外码只在发射请求中传输，界面不显示（与网页手动控制台口径一致）。
