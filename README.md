# Hongwai Next

Voice-controlled IR + Multi-TV LAN Video Director + Presentation Control。

`hongwai-next` 将声纹识别、ASR、红外发射、演示控制与多电视局域网视频导播整合到 Windows 主机。配套的纯屏幕 RustDesk receiver/sender fork 位于同一公开仓库的 [`hongwai-next-rustdesk-p0` 分支](https://github.com/zb262035/hongwai/tree/hongwai-next-rustdesk-p0)，本分支保存 Director、Python 识别服务和 Web 控制台。

## 核心功能

- **多源 LAN 视频**：接收最多 4 路 Windows/macOS 发送端屏幕；Windows 主机由 `hongwai-director.exe` 配合 headless `librustdesk.dll` 接收、解码与导播。
- **TV1 多源布局**：`Single`、`2-Split`、`1-Big-3-Small`、`2x2 Grid`。
- **TV2 独立节目切换**：独立选择节目源，自动隐藏离线来源。
- **TV3 演示输出**：PowerPoint COM 或 standalone HTML deck，支持本机 Win32 窗口定位与恢复。
- **独立物理输出**：通过主机 HDMI/DP 连接电视，以硬件身份绑定输出；设备变化进入 `PendingRebind`，避免错误投放。远端 `remote_display` 是发送端屏幕编号，与本机物理输出分开管理。
- **语音与演示导播**：Voiceprint + ASR、USB-serial IR 发射、演示关键词时间线与 Director Console。
- **便携 Windows 发送端**：独立 `hongwai-sender.exe`，通过 `scripts/package_win_sender.py` 打包，无需完整 RustDesk GUI。

## 安全与产品边界

- 产品严格 **view-only / screen-only**：不提供远程键盘、鼠标、剪贴板、文件传输、音频或 terminal 功能。上游完整客户端仅作诊断参考。
- Director 控制平面仅监听 loopback `127.0.0.1:35890`，使用 per-session tokens；来源凭据由 Windows DPAPI credential vault 保护。令牌不要放入 URL、源码或共享文件。
- **Direct-IP 模式没有 transport TLS**，仅限可信 LAN；不要直接暴露到公网。控制平面鉴权与 DPAPI 存储保护不等于视频传输加密。

## 获取源码

在计划存放项目的父目录执行：

```powershell
git clone -b hongwai-next https://github.com/zb262035/hongwai.git hongwai-next
git clone -b hongwai-next-rustdesk-p0 --recurse-submodules https://github.com/zb262035/hongwai.git hongwai-next/rustdesk-p0
cd hongwai-next
```

`rustdesk-p0` 是独立 checkout；必须获取其子模块（包括 `libs/hbb_common`）。模型、运行数据、凭据和构建产物不随源码分发。

## Windows 构建与配置

准备 Windows x64、Git、Rust/MSVC toolchain、Visual Studio 2022 C++ Build Tools、Windows SDK、LLVM/libclang、CMake/NASM、vcpkg，以及独立 Python 3.10+ 环境。RustDesk 原生依赖包括 libvpx、libyuv、opus、aom，使用 `x64-windows-static` triplet；配置 `VCPKG_ROOT` 和 `LIBCLANG_PATH`。锁定依赖与工具链参考 [P0 构建记录](docs/p0/README.md) 和 [版本记录](docs/p0/rustdesk-lock.json)，其中历史本机路径需按自己的环境调整。

在已加载 MSVC x64 环境的终端、项目根目录运行：

```powershell
# Director → director-runtime/target/release/hongwai-director.exe
cargo build --manifest-path director-runtime/Cargo.toml --release --locked --bin hongwai-director

# Headless receiver → rustdesk-p0/target/release/librustdesk.dll
cargo build --manifest-path rustdesk-p0/Cargo.toml --release --locked --features flutter,vram,hwcodec,hongwai-p0 --lib

# Pure-screen sender → rustdesk-p0/target/release/hongwai-sender.exe
cargo build --manifest-path rustdesk-p0/Cargo.toml --release --locked --features flutter,vram,hwcodec,hongwai-p0 --bin hongwai-sender

# Python 服务依赖：在独立环境中安装，勿安装 CPU 版 onnxruntime
python -m pip install -r requirements.txt --extra-index-url https://download.pytorch.org/whl/cu126

# Windows 便携发送包 → dist/hongwai-sender-win-x64.zip
python scripts/package_win_sender.py --sender-exe rustdesk-p0/target/release/hongwai-sender.exe
```

首次构建需要下载依赖；缓存完整后可使用 `--offline`。上述命令构建 Windows 产品目标；macOS 屏幕发送端需在 macOS 配置原生依赖并授予屏幕录制权限，不能使用 Windows 便携包。

当前启动脚本、打包器及部分运行时默认值针对 `C:/hongwai-next`；打包器强制检查此根目录。直接复用时请将项目放在该目录，并准备独立 Python `C:/hongwai-next-tools/python-env/python.exe`。其他位置或 Python 环境需先调整脚本配置与路径检查，再验证构建和启动；不能只复制命令就假定可用。语音模型需另行准备，见 [models/README.md](models/README.md)。

## 启动与使用

在项目根目录运行或双击：

| 脚本 | 用途 |
| --- | --- |
| `start-director.bat` | 启动 Director + Recognition，显示物理输出窗口 |
| `start-director-preview.bat` | 仅浏览器预览，关闭物理输出窗口 |
| `stop-director.bat` | 停止本项目导播进程 |

启动后打开 `http://127.0.0.1:35890/director.html`，使用本次启动生成的 operator token 登录。在发送电脑上解压便携包、运行 `start-sender.bat`，交互输入本次会话密码；主机通过 DPAPI Vault 登记凭据，添加 Source，然后分别绑定 TV1/TV2/TV3 的本机物理输出。绑定失效时先完成 `PendingRebind` 确认。

自动录音与模型预加载默认关闭。演示控制需显式选择 PowerPoint COM 或 HTML backend；使用说明见 [PPT 控制](docs/ppt-control.md)。

## 离线回归与验收

```powershell
python -m unittest discover -s tests/unit -v
python tests/diagnostic/test_ppt_logic.py
```

软件回归通过不代表真实设备验收完成。四路无线视频性能、三台物理电视热插拔、PowerPoint/HTML 实机、麦克风、IR 与长时间运行需按 [硬件验收 Runbook](docs/p4/HARDWARE_ACCEPTANCE_RUNBOOK.md) 单独留证。

## License 与对应源码

修改后的完整 RustDesk 源码由 [`hongwai-next-rustdesk-p0` 分支](https://github.com/zb262035/hongwai/tree/hongwai-next-rustdesk-p0) 以 **AGPL-3.0** 提供，许可证全文见 [`rustdesk-p0/LICENCE`](https://github.com/zb262035/hongwai/blob/hongwai-next-rustdesk-p0/LICENCE)；第三方组件保留各自许可证与版权声明。

分发本系统或其二进制时，应提供与实际版本匹配的完整 corresponding source，包括本分支的 Director/运行时源码、RustDesk fork、所有子模块、修改、锁文件和构建说明，并履行适用的网络交互源码提供义务。动态加载 `librustdesk.dll` 不规避 AGPL-3.0 义务。便携包附带许可证和校验清单，但不能替代对应源码交付；发布前需核对 [compliance manifest](docs/p4/compliance-manifest.json) 与实际源码、产物版本一致。
