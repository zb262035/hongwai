# Windows 发送端热键 v1 验收交接

开发分支 `codex/hotkey-v1` 从 `38e35dc` 开始，交接前已同步开发主线至 `ec4613d`，包含多人轮流发言和取消慢推理自动降级的修复。以下评审差异以 `ec4613d` 为基准。当前验收目录为 `C:\hongwai-next\.hotkey-dev`，和现场使用的父工作区隔离。对应 agy 会话 `a642167d-5b11-4f52-ba26-c875fb8db15b`。设计和接口见 [HOTKEY_V1](contracts/HOTKEY_V1.md)。

## 从这里复核

在本机 PowerShell 中执行下列命令。第一组查看改动，第二组在隔离目录重建两个 Director 构建和测试客户端，复核归档与实际文件。检查按需运行，没有任何计划任务。

```powershell
Set-Location -LiteralPath C:\hongwai-next\.hotkey-dev
git status --short --branch
git diff --stat ec4613d..HEAD
git log --oneline ec4613d..HEAD

$py = 'C:/hongwai-next-tools/python-env/python.exe'
& $py scripts/verify_hotkey_v1.py --packages
```

- 结果保存在 `dist/hotkey-verification.json`，其中包括当前提交、各组结果和三个压缩包的 SHA-256。详细输出在 `data/hotkey-checks/`。`packaged-ingress` 使用主包内的 Release 版 Director 复跑热键联调测试，这一组不计入新增用例。删掉 `--packages` 可单独复测代码。
- 核验需要本机已有的 .NET 8、离线 NuGet 缓存、Rust 工具链及离线缓存、Node.js、Chrome 和隔离 Python。界面检查使用独立临时浏览器配置。客户端测试短暂注册 Ctrl+Alt+Shift+F20 做冲突检查，不合成键盘输入。
- 常规接口使用回环临时端口。真实无设备启动检查沿用 35989 和 35988。若端口被占用，请在空闲环境复核。不要停止现有服务，也不要启动现场启动脚本。
- 核验会校验源码清单。若本地已做新改动，先检查 `git diff` 和子仓库差异。当前清单绑定分支、工作目录、嵌套仓库和工作树字节，审核时请保留原件。
- 只复测联调时，在已有构建上运行 `& $py -m unittest tests.unit.test_hotkey_ingress tests.unit.test_hotkey_panel tests.unit.test_hotkey_timeline tests.unit.test_supervisor_fault_injection -v`。

## 核心验收项

| 环节 | 应当观察到的结果 | 主要证据 |
|---|---|---|
| 手动优先 | TV2 和 TV3 各自串行，排队时自动动作不能插队，超时操作不会在队列释放后补执行 | `director-runtime/src/control_lane.rs`、`domain_api.rs` 单元测试 |
| 双机争用 | 两台设备根据同一个手切代次发起切源，只有一次成功，另一条显示 `stale_view`。自动切换不改变手切代次 | `test_hotkey_ingress.py`、`director/src/control_authority.rs` |
| 同讲者恢复 | 手切后旧录音无效，取得新围栏后同一讲者再次说出已配置的切屏口令可触发。没有新增随意说话即切源的模式 | `test_listen_speaker_evidence.py`、`test_p3_speaker_video.py`、真实变更通知测试 |
| 暂停归属 | 热键暂停作用于 TV2 和 TV3。另一台配对设备可以解除该暂停，不能解除导播锁、急停或开启自动联动 | `test_hotkey_ingress.py`、`test_hotkey_panel.py` |
| 回退与重说 | 从第 1 页第 2 步退至第 1 步，仅第 2 步及之后的关键词恢复。旧匹配和旧回执不能提交，缺少步数时等待确认 | `test_hotkey_timeline.py`、`test_real_html_animation_round_trip_in_offline_browser` |
| 故障与去重 | 翻页不重试，切屏在 1 秒内可用同一编号重试。暂停、改键、掉线和重启后不会重放失效按键。吊销会取消未派发的请求 | `tests/hotkey-client/`、`test_hotkey_ingress.py` |
| 识别进程退出 | 独立 Director 仍能接收配对设备的切源和翻页，识别恢复后自动联动保持关闭。旧会话无权提交 | `test_supervisor_fault_injection.py` |
| 打包 | 两个发送端包含同一份 `hongwai-hotkey.exe`。Studio 包含两个压缩包、编译所需的模板及源文件 | `test_release_packages.py`、`scripts/build_release_packages.py --verify-only` |

## 现场使用

1. 在隔离的验收机上启动匹配版本的导播服务。先添加画面源，明确选择演示后端和文稿。不要把远端显示器编号当作导播机的电视输出编号。
2. 解锁一体台，从「现场导播」点「发送端热键」，或在视频设置里展开「Windows 发送端热键」。独立 Director 控制台也有相同面板。监听默认关闭，选定导播机私网 IPv4 后启用，端口默认 35892。127.0.0.1 仅供同机测试。
3. 点「配对设备」，填名称和关联画面源。可限定发送端 IP，默认留空。用可信方式将一次性配对信息交给指定电脑。在电脑上打开 `hongwai-hotkey.exe`，粘贴整段内容，逐字核对指纹后保存。清除本机剪贴板及配对显示。导播台不会再次显示原密钥，遗失请吊销重配。
4. 添加组合键，选择 TV2 任意来源、TV3 上一步或下一步、暂停或恢复，点「保存并下发」。每组检查「已注册」和错误号。1409 表示组合键已占用，换键后重新下发。F12 保留，字母或数字需要修饰键。未配置时不注册任何键。
5. 关闭配对窗口后已配对的客户端在后台运行。两种发送程序会自动拉起同一会话中的热键程序。结果只在导播台显示。再次双击热键程序可更新地址、解除本地配对或退出。吊销授权须在导播台操作。
6. HTML 需要使用随包的新版 `static/ppt-bridge.js` 并接入专用演示桥。自定义演示需提供 `__pptStatus()` 和 `__pptStep(direction)`，可参考 `templates/html_test.html`。异步步进应返回 Promise。演示桥凭据只用于首帧认证，不放入地址和日志。
7. 核对热键暂停与全局急停。断开网卡后不切换到其他网卡，恢复时由导播台重新启用。结果未知时先查看真实画面和记录，尤其不要盲目再按一次翻页。

## 产物与边界

- `dist/release/HongwaiStudio-App-win-x64.zip` 是本机复核用主程序包，包含 Director、工作台、两个发送端、源码与清单。沿用本机隔离 Python，未打入 Python 环境和模型。启动桌面壳需要 WebView2 Runtime。
- `dist/hongwai-sender-win-x64.zip` 和 `dist/hongwai-cast-sender-win-x64.zip` 分别为常规共享和高速投屏发送端。Windows 热键客户端、两个启动程序、Studio 桌面壳和 Director 在本分支编译。沿用已有的 RustDesk 发送核心、接收 DLL 及 FFmpeg。
- 本次隔离构建保留了父工作区已有的 RustDesk 子仓库 `src/bin/hongwai-sender.rs` 差异，清单按实际字节生成并记录子仓库状态。该差异未提交到上游。外部分发前还需核对源码、许可和二进制来源。
- 已做回环 TLS、真实浏览器动画、Win32 注册、识别进程故障和模拟 COM 检查。还需在两台实体发送机上验证无线网络、真实休眠唤醒、组合键、真实 PowerPoint/WPS 动画与各电视画面。详细现场步骤见[硬件验收手册](p4/HARDWARE_ACCEPTANCE_RUNBOOK.md)。没有改动正在运行的安装。macOS 热键不在本期范围。
