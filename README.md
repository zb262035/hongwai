# Hongwai — 语音控制红外发射与 PPT 演示系统

本仓库包含两套清晰隔离的版本分支，请按需切换：

| 分支 | 说明 |
| --- | --- |
| **`main`（当前分支）** | **原版纯 Python 轻量版（v2.0.1）**：声纹识别 + 本地语音识别（SenseVoice / Paraformer / KWS）+ USB 串口红外发射 + PowerPoint COM / HTML 演示控制。无需编译 Rust / RustDesk。 |
| **[`hongwai-next`](https://github.com/zb262035/hongwai/tree/hongwai-next)** | **新版多电视局域网视频导播一体化系统**：在原版语音/红外/PPT 基础上，新增 4 路局域网屏幕接收、TV1 多源分屏布局、TV2 独立节目切源、TV3 演示与本机窗口一键定位、独立 HDMI/DP 物理输出绑定与 DPAPI 凭据库。 |
| **[`hongwai-next-rustdesk-p0`](https://github.com/zb262035/hongwai/tree/hongwai-next-rustdesk-p0)** | 新版配套的纯屏幕 RustDesk 无头接收端（`librustdesk.dll`）与便携 Windows 发送端（`hongwai-sender.exe`）完整源码（**AGPL-3.0**）。 |

> 如果需要**多电脑投屏 + 多台电视分屏导播**，请直接切换到 [`hongwai-next`](https://github.com/zb262035/hongwai/tree/hongwai-next) 分支并查看该分支的 `README.md`。

---

## 本分支（`main`）核心功能

- **声纹 + 语音识别**：FSMN-VAD 流式端点检测 + SenseVoice ONNX / Paraformer 流式字幕 / KWS 热词唤醒 + ERes2NetV2 / CAM++ 声纹识别。
- **USB 串口红外发射**：语音指令匹配后经串口发射红外码，同时提供手动兜底控制台（`/manual.html`、`/sd`）和装机自检页（`/selfcheck.html`）。
- **演示翻页同步**：支持 Windows 原生 PowerPoint（`win32com`）以及基于 WebSocket 桥接的 HTML 演示页（`static/ppt-bridge.js`），提供关键词时间线演示导播台（`/console.html`）。
- **macOS 辅助热键端**：`mac_hotkey/` 下附带 Swift Package 菜单栏全局热键客户端。

## 快速开始（Windows / Python 3.10+）

```powershell
# 1. 创建并激活独立 Python 3.10+ 环境（勿安装 CPU 版 onnxruntime，避免覆盖 onnxruntime-gpu）
python -m pip install -r requirements.txt --extra-index-url https://download.pytorch.org/whl/cu126

# 2. 下载或准备语音模型到 models/ 目录（模型文件体积较大，不随仓库分发）
python scripts/download_models.py

# 3. 环境检查与启动服务（默认监听 :35789，手动兜底台 :35788）
python scripts/diagnose.py
python -m app.main
```

启动后访问：
- 主控制台：`http://127.0.0.1:35789/`
- 演示导播台：`http://127.0.0.1:35789/console.html`
- 手动兜底台：`http://127.0.0.1:35788/manual.html`
- 装机自检：`http://127.0.0.1:35789/selfcheck.html`

## 离线诊断与文档

- 演示控制说明：[docs/ppt-control.md](docs/ppt-control.md)
- 诊断脚本说明：[tests/diagnostic/README.md](tests/diagnostic/README.md)
- Nginx HTTPS 反代参考：[deploy/README.md](deploy/README.md)
- 运行时数据（`data/`、`models/`、`logs/`、`deploy/certs/`）均已忽略，不会随源码入库。
