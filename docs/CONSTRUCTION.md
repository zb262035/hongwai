# 施工记录

开发目录：C:/hongwai-next；保护目录：C:/hongwai（禁止写入）。
分支 develop/h0-isolated，基于 baseline-2026-11-16。

S0 已完成：Gogs基线与本地完整备份、远端克隆恢复校验。
H0 进行中：独立端口35889/35888、默认回环监听、默认关闭PPT自动录音；串口有限写超时和短写失败；快速路径不复用旧身份。
H0 已实现统一 PPT 路由及 API/WS 鉴权，离线回归与无设备真实启动检查通过。待完成真实设备联调。P0 依赖准备和桥接验证已推进，原版 Windows 编译已通过，多屏验收尚未通过。

开发目录不链接旧目录的data/models，不调用旧启动脚本。不启动硬件联调，除非先有独立运行配置及明确的设备测试安排。
主/手动入口已实施接口认证；后续记录按时间列出，早期“尚未实现/启动”的描述仅代表当时状态。离线与无设备检查不替代硬件验收。

首批验证：7项离线模拟回归通过；app下22个Python AST通过；git diff --check通过；原目录源码与Git文件哈希未变化。尚未启动应用或硬件。

## H0 第二批（2026-11-16）

- PresentationRouter单例：手动next/prev/goto、语音goto、测试跳页及HTML专用接口共用；状态轮询读取已选后端。
- 页面顶部显式选择后端；未选拒绝动作，HTML掉线冻结，跟页运行时禁止换后端。手动发送完成不据此伪造已确认页码。
- 新增主/备用入口共用ASGI鉴权，覆盖API、文档和WebSocket；同源浏览器登录使用HttpOnly/SameSite cookie，脚本客户端可用Bearer。每次启动生成新令牌，不写入日志和URL；拒绝不在白名单中的Origin，移除CORS通配。
- 开发启动器通过父进程临时环境传令牌，启动窗口显示一次；默认不对局域网提供服务。跨源HTML演示部署需后续受控配置，不能直接沿用旧部署说明。
- 开发手动台固定同源，不继承旧manual_api_base；portal/chrome/HTML桥/代理模板指向新端口，避免误入旧服务。
- 旧PPT诊断原先构造已废弃的_segments字段并断言旧角色隔离，已改为内存_merged时间线及当前跨角色去重语义；不连接运行数据库。

验证：23项unit回归通过；PPT诊断5组通过；ego-browser对35991模拟设备fixture实际验证未登录跳转、登录、选择HTML和状态反馈。模拟fixture已停止；未启动真实app.main、模型、麦克风、串口或PPT。

待验收：真实新副本启动/界面与PPT/HTML联调；原生文稿身份绑定和HTML动作ACK仍属P2，不能把后端选择当成固定deck。H0代码已推进，不宣称现场验收完成。P0接下来核查RustDesk固定版本、Windows构建工具链和原版构建；缺实机/来源端的验收项单独标记待测。

## P0准备（2026-11-16）

RustDesk 1.5.3及子模块已检出到C:/hongwai-next-rustdesk，未修改上游业务源码。隔离工具目录C:/hongwai-next-tools，Rust1.75.0、Flutter3.24.5/Dart3.5.4、固定vcpkg已运行验证。锁文件、许可证和上游工作流哈希见docs/p0/rustdesk-lock.json。

MSVC安装权限确认被取消，日志0x80070642，未安装；LLVM/WindowsSDK、vcpkg原生依赖、对应提交bridge CI产物与定制引擎仍缺。preflight明确返回未就绪；尚未构建RustDesk、未做多屏/网络实测。按固定源码已定位上游多UI共享连接与RGBA分发路径，先验证已有机制，再决定新增渲染代码。

后续顺序：补齐构建依赖及来源凭据→原版构建→单路/双UI单连接单解码验证→2/4路与三电视实测。未过P0不进入产品化开发。


## P0准备第三批

LLVM15.0.6通过便携解包完成并验证clang运行；Flutter Windows库预缓存完成；定制引擎在隔离SDK中备份后覆盖，10个文件哈希一致。原运行目录未改动。

Dart锁定依赖取得，但Flutter插件链接被Windows符号链接权限阻止；等待用户决定是否启用开发者模式。MSVC/WindowsSDK仍缺。Rust锁定依赖首次下载遇到TLS错误，正在使用进程级OpenSSL后端重试，不关闭证书校验、不改系统Git配置。固定commit的桥接产物仍缺。构建前置检查继续明确未就绪。


## P0当前会话硬件证据

已增加并运行只读显示盘点脚本；当前会话仅枚举1个显示区域，WMI连接信息不受支持。数据见docs/p0/display-inventory.json；不能据此确认物理面板数量或分辨率。三电视加操作屏输出验收仍需具备真实输出的本机会话。Rust依赖下载任务仍活跃，继续跟踪；系统安装/开发者模式问题等待用户答复，不重复安装或修改系统设置。


## P0阻塞审计

Rust下载任务已终止并成功，离线锁定获取复核通过，源码及锁文件未变。已连续多个P0施工轮次确认MSVC/WindowsSDK缺失及系统权限待答复；符号链接支持和bridge生成方式也待用户决定。此前不依赖这些条件的工具/缓存准备已完成，现在不能继续原版构建，不越过P0闸门开发产品功能。等待用户处理已发出的确认后继续；不是完工，也不修改旧目录或重启旧服务。


## 2026-11-17 桥接授权后的实际进展

已按用户明确例外授权运行固定codegen1.80.1，取得预编译工具并核验上游checksum，补齐全工作区Cargo缓存；生成命令退出0，但生成输出未通过Dart分析（130项），ffigen缺标准头文件。已保存哈希并隔离无效输出，不误计为桥接闸门通过。SDK包只解头文件，未执行安装；目前仍缺经验证的VC运行库头文件。MSVC与开发者模式确认尚未收到，未修改系统设置。原C:/hongwai继续保持只读保护。


## 2026-11-17 可用本地桥接与插件环境

所需环境已获用户持续授权。项目内32个目录联接解决插件准备，pub get锁定模式通过；无需全局开发者模式修改。有效桥接产物已生成、静态校验、结构布局对照和实际归档恢复验证通过，6文件已存入版本化ZIP。Flutter全套172通过/1跳过/1因真实符号链接权限失败，未把环境失败改成跳过。

原生MSVC安装仍受Windows安全桌面UAC不可操作限制；最新安装器退出1602。离线布局命令也被自动审批拒绝，仅返回blocked by policy。当前P0闸门仍未通过，后续优先打通原生编译环境；不进入P1产品化。


## 同版本原生 FFI 验证

已用本地生成绑定成功调用上游官方1.5.3原生DLL的只读版本接口，得到1.5.3，探针退出0。MSI官方digest及DLL字节hash均已记录；只提取库，不安装MSI，不调用mainInit/远控/服务/硬件。此验证不替代本机原版构建，MSVC/SDK环境仍待打通。

## 2026-11-17 H0 独立运行环境与真实启动验证

- 独立 Python 环境：`C:/hongwai-next-tools/python-env`，通过 Conda `--clone --offline --copy` 从现有环境复制；不在旧环境安装依赖。Python 3.10.21、PyTorch 2.8.0+cu126、ONNX Runtime GPU 1.23.2，CUDA provider 保留。
- 三个启动批处理固定使用新环境。`scripts/start_dev.py` 默认 `HONGWAI_PRELOAD_MODELS=0`、自动录音关闭、该模式对子进程隐藏 CUDA。此开关只控制启动加载；用户主动调用模型/录音/设备操作仍可能产生相应行为。
- 真实 `app.main` lifespan、主/手动两个入口鉴权与关闭均通过：`python -m scripts.h0_startup_smoke`（固定验证端口 35989/35988）。新数据库仅创建在新项目目录，未复制生产数据。证据 `docs/h0/startup-smoke.json`。
- 新环境执行 23 项单元测试和 5 组 PPT 逻辑检查均通过；本次验证没有进行推理、录音、串口通信或原生 PPT 操作。硬件验收仍待执行。

## 2026-11-17 Windows 原生构建环境补齐

微软官方 Build Tools 2022 17.14.45 已安装至 C:/hongwai-next-tools/vs2022，安装退出0；MSVC 14.44.35207 和 Windows SDK 10.0.26100.0 的最小 Win32 编译/链接/运行探针通过。P0 环境预检首次全部通过。安装结果和探针哈希见 docs/p0/windows-build-tools.json；enter_p0_msvc.ps1 只为当前进程加载 MSVC 环境。

vcpkg 原生依赖已启动真实编译，使用固定上游 manifest、x64-windows-static 和并发4。环境就绪不等于原生依赖/RustDesk 编译完成，更不等于多屏验收通过。此前的安装权限阻塞已解决；历次失败记录保留。

## 2026-11-17 原版 RustDesk Windows 构建通过

16项vcpkg原生依赖全部安装成功，Rust原生库Release编译通过，Flutter Windows应用构建通过，整体命令退出0。自编译原生库经本地桥接真实调用 mainGetVersion 返回1.5.3；未调用mainInit或设备动作。ZIP整包已校验CRC与91个运行文件的SHA256。证据和产物位置见 docs/p0/native-build.json、native-local-ffi-smoke.json。

旧项目180个基线文件再次逐一校验，无变化。下一道闸门是原生GUI与真实远控/多屏测试；没有通过现场实验前，不宣称单解码、多屏性能或完整P0通过，也不进入P1产品化。

GUI启动补查：--no-server 测试进程已创建本地窗口，但Computer Use捕获连续两次超时。新进程7084已关闭，原有RustDesk进程保留。GUI渲染尚未验证；原生配置使用Windows已知文件夹，APPDATA环境覆盖本身不足以证明隔离。该项见 docs/p0/native-ui-smoke.json，不计为GUI验收通过。

## 2026-12-04 架构审阅、H0/P0 问题修复与 V2 修订

- 已完成 H0/P0 审阅问题修复并经独立回归验收（`883d8f0` / `rustdesk-p0` `ee9bdf4`）：统一演示命中提交与执行成功强绑定、手动跳页状态重观测与语音抑制窗口、`PresentationRouter` 显式后端状态/启动校验、SQLite 跨线程回收修复、`main.py` 缺失 `import queue` 修复、以及 `rustdesk-p0` `texture_uploads_accepted` 逐帧统计与 `session_add_existed` 会话类型拦截修复。
- 架构与路线修订已固化至 `docs/ARCHITECTURE_V2.md`：
  1. `HongwaiP0` 仅用于 P0 传输/解码/清晰度验证；P1 导播输出改为原生 Rust `FrameDistributor` + Win32 无边框独立输出窗口（D3D11/WGPU 合成），不再投入 Flutter 多窗口产品化。
  2. 进程拓扑由 3 进程简化为 2 进程（`Director` 统筹控制权权威、视频引擎、本地控制 API 与 HTML 桥；`Recognition` Python 进程只负责识别证据与提案），去掉跨进程租约/离线锁复杂度。
  3. 后续按 `docs/ARCHITECTURE_V2.md` 第 3 节小颗粒度切片（Slice 1..9）逐片实施与逐片验收。

## 2026-12-04 MASTER_PLAN_V2 全切片（A1–F3）软件交付与本机验收

以 `docs/MASTER_PLAN_V2.md` 双方批准（Antigravity + Codex Round 3 APPROVE）为交付基线，A1–F3 软件切片已落地；下列是软件范围完成记录，不表示现场硬件全部通过。

- A1–A4：冻结协议/权威向量、隔离接收接口、Python/Rust 控制权一致性与 stack/standalone 模式边界；自动 IR 纳入提交/回执和不可逆发送窗语义。
- B1–B3：纯 std 合成内核、锁定 runtime 依赖、凭据保护与独立 Win32 输出窗口、D3D11/GDI 呈现及本机窗口生命周期验证。可选 B4（GPU 着色器合成/NV12 直出）不属于已完成必选切片，仅在真实四路性能证据触发后实施。
- C1–C4：HTTP/WS 鉴权与协议负向验证、来源/布局/绑定/预览 API、版本化 RustDesk DLL ABI、SessionPool 重连 epoch 与资源回收。软件/协议测试不证明无线实屏性能。
- D1–D4：独立 HTML Origin/专用 bridge_token/ACK、固定文稿身份与防歧义、持久 STA COM worker、Recognition 观测与终态回执闭环；mock COM 不等同真实 PowerPoint 放映验收。
- E1–E3：导播控制台/绑定向导、带采集时间的新鲜声纹证据、speaker_video_bindings 与 off/shadow/live、评测工具；合成 500 片段仅验证评测管道，不能满足 P3 真实语料闸门。
- F1–F2：双服务监督/会话轮换/脱敏日志、真实双进程自动故障注入验证面、快照优先迁移与回滚。双进程自动化验证不等同八小时真实会场稳定性。
- F3：新增 `scripts/generate_compliance_manifest.py`、`docs/p4/compliance-manifest.json`、`tests/unit/test_compliance_manifest.py` 与 `docs/p4/HARDWARE_ACCEPTANCE_RUNBOOK.md`；清单固定源码身份/协议与锁文件哈希/依赖清单，明确动态加载 librustdesk.dll 不规避 AGPL-3.0 对应源码、补丁、构建说明及通知义务。生成器不采集运行令牌、远程 URL 或本地凭据。

验证分层：软件回归、共享协议向量、本机窗口生命周期、双进程自动故障注入分别提供软件层证据；本条记录不将历史验证或本机能力扩大为物理现场通过，也不声称本次重跑了全仓库 Rust/Python/双进程套件。F3 本次命令与结果以交付报告为准：清单 `--verify` 和专用单测。

**待现场执行**：Windows/macOS 无线 1→2→4 路 1080p30、三台物理电视加操作屏绑定/热插拔、真实 PowerPoint COM 和独立 HTML 窗、真实麦克风 >=500 片段（corpus_kind=real）P3 闸门、真实串口红外急停提交点、8 小时压测及全流程彩排。全部依 `docs/p4/HARDWARE_ACCEPTANCE_RUNBOOK.md` 留证并签署 Go/No-Go；目前仍 Pending，软件交付完成不代表硬件验收完成或已获发布许可。


## 2026-12-05 Review remediation R2-C

Review Round 1 remediation commits R1 `51b8467`, R2 `16e7237`, R3 `9bef321`, R4 `4fafbe8`, R5 `c85eba8` and Round 2 batches R2-A `e57df88`, R2-B `7f30f10`, R2-C (this commit) address the verified review findings. R2-C removes plaintext credential files in favor of bounded in-memory stdin provisioning and interactive TTY delivery, and binds the compliance manifest to all tracked workspace and rustdesk-p0 file contents (excluding the manifest itself). Software regressions do not establish hardware acceptance.

## 2026-12-11 PPT 跟页复诊与修复

- 本机记录中 122 次已发出的脚本跳页均有成功回执。第 19 页的「自检完成」在 18:51:01 被转写为「自己完成全部」，继续讲第 20 页的完整锚点时超出单页窗口。另有完整关键词被声纹提前拒绝，以及试音后回到第 1 页仍保留旧进度的情况。
- 台词跟页在等待声纹前处理，流式完整词可先行。相对翻页口令、TV2 切屏和常规绑定继续使用身份判定。默认窗口为 2 页，允许用完整关键词跨过一个漏页。已确认回翻时重算进度，过期的排队锚点和旧回执不能复用。
- 四字词仅在当前等待的下一页容许单字同音替换。近音仍等完整词或人工操作。脚本内容、现场声纹采样和正在运行的服务由现场照常管理。
- 16:08–16:30 的 ASR 中位耗时为 65 ms，18:20–19:20 为 767 ms，晚间峰值 1105 ms。旧日志仅包含整段 ASR 耗时，CUDA 会话缓存退化和 GPU 资源争用均缺少直接证据。新增前端与编码解码分段计时。CUDA FP32 对 8 秒内语句连续 4 次编码解码耗时至少 250 ms 时，本次运行改用本地 INT8 CPU。INT8 加载失败会继续使用已装载会话，模型设置保持原值。
- `python -m scripts.benchmark_sensevoice` 通过生产 INT8 CPU 转写入口计时。四位讲者既有的 24 条 WAV（2.82–3.33 秒）共 720 次推理，中位 58.6 ms、P95 66.1 ms、最大 90.5 ms。同一模型自带样本切成 0.7–8 秒做 240 次推理，至 5 秒的 200 次全部低于 100 ms，含 8 秒时 P95 为 120.1 ms。该数据覆盖本机离线转写耗时。上电视延迟和 CUDA 两小时后的原因仍需带新增分段日志按现场条件复测。

### SenseVoice 等长片段复诊和回放

- 运行日志中标为 2.0 秒的音频，16:08–16:30 的 ASR 中位耗时为 64.5 ms（6 段），18:20–19:21 为 788 ms（23 段）。两组声纹中位耗时分别为 45.5 ms 和 45 ms。录音时长增加无法解释这次延迟变化。17:29:47 到 18:12:36 有约 43 分钟未记录 ASR 结果，间隔两端分别为 343 ms 和 749 ms。仅凭整句日志无法区分形状变化、会话老化与现场 GPU 负载。
- 8 秒 INT8 CPU 样本用不同线程数和进程 CPU 掩码比较。前端中位约 9–11 ms，最短的整句中位仍是 114.9 ms。保留当前线程设置。此处测量只覆盖测试 WAV 的计算时间。
- 离线回放可指定后端并记录特征帧数、前端耗时、编码解码耗时及整句耗时。CUDA 模式验证实际 provider，定时记录显存、GPU 利用率、时钟和温度。形状扫描中每组穿插相同的 1.3 秒和 2 秒音频，便于比较同样输入在长期运行及会话重载前后的表现。回放不连接应用和运行数据库。

独立 GPU 窗口内，运行下面的命令采样同一会话两小时，再重载并继续采样五分钟。命令只使用开发副本自带的音频与模型。

```powershell
& C:/hongwai-next-tools/python-env/python.exe -B -m scripts.benchmark_sensevoice --backend cuda --seconds 7500 --interval 4 --reload-after 7200 --sweep-shapes --trace > logs/sensevoice-cuda-replay.jsonl
```

同一段音频在相近 GPU 负载下，重载后立即恢复，支持排查会话状态。重载后依然慢且耗时随 GPU 指标变化时，再做有、无导播并发负载的对照。当前现场进程仍运行，CUDA 长时回放和 8 秒句子低于 100 ms 的验收待安排。

### SenseVoice 长句 CPU 剖析

- 用同一条 8 秒样本对照 ONNX Runtime CPU 设置，每种设置计时 20 次。默认顺序执行的 P95 为 123.6 ms，复测为 129.9 ms。扩展优化级别为 131.4 ms，改为并行执行后为 213.0 ms。各组转写一致，保留默认设置。
- 独立算子跟踪中，`DynamicQuantizeMatMul` 每次推理累计约 68 ms，`Transpose` 约 14 ms。跟踪会增加开销，上述端到端数据来自关闭跟踪的运行。主要耗时集中在编码器，单独调整前端不足以达到长句指标。
- 从四位角色的已有录音中各取六段 8 秒窗口，按当前 Silero 和生产分句逻辑处理。24 段中 8 段被切分。CPU INT8 对 37 段结果分别重复转写 12 次，文本一致。16 段未被切分的 8 秒长句共 192 次，P95 为 129.4 ms，均超过 100 ms。分句后、至多 5 秒的片段共 216 次，P95 为 67.2 ms，全部低于 100 ms。
- 现场导播进程在当前抽样仍有 3D GPU 活动，RTX 4060 显存约占用 5,100 MiB。这次 CPU 跟踪没有采集历史 CUDA 算子数据。CUDA 长时性能仍需在独立窗口内对照验证。

### 2026-12-12 SenseVoice CUDA 长时实测

- 22:20 至次日约 00:25 用项目自带的录音独立回放，按约 4 秒间隔扫描 0.7–7.96 秒输入。实际首选 provider 为 CUDA，现场导播和识别进程持续运行。录音和模型来自开发副本，回放直接走 ASR 引擎。
- 共 1,871 次推理。首条 1.3 秒冷启动样本耗时 195.4 ms，其中编码解码 193.5 ms。此后的 1,870 次 P95 为 45.4 ms，最大 62.4 ms，均低于 100 ms。7.96 秒输入共 12 次，最大 59.5 ms。1,748 次同录音重复转写一致。
- CUDA 会话连续运行两小时后重建，耗时 2.27 秒。重建前约五分钟 P95 为 56.1 ms，重建后约五分钟 P95 为 58.0 ms。同一段 2 秒音频在两段的中位分别为 32.9 ms 和 37.2 ms。新会话未观察到恢复型降幅，原现场的 700–800 ms 延迟未复现。
- 同一进程加载 SenseVoice FP32 CUDA 和 ERes2NetV2 CUDA，使用相同样本做「仅 ASR / 并发 / 并发 / 仅 ASR」对照。7.96 秒输入的 ASR P95 从 46.9 ms 升到 75.3 ms，仍低于 100 ms。随后对四位角色既有录音中 16 段经当前分句逻辑保留的 8 秒长句各测 6 次，声纹并发时 ASR P95 为 76.5 ms，96 次均低于 100 ms，最大 77.8 ms。
- 现有证据表明，长时运行、变长输入和短时声纹并发在本次负载下均未产生原先的百毫秒级增长。原现场日志缺少当时的分段计时和 GPU 遥测，仍需要现场复演时同步采集。保留已有流式先行、分段日志及慢推理后切换方案。
- 原始结果留在本机 `logs/sensevoice-cuda-replay-20261211-222033.jsonl`、`logs/sensevoice-cuda-vpr-ab-20261212.json` 和 `logs/sensevoice-cuda-real-8s-20261212.json`。这些耗时覆盖模型转写，不含现场收音断句和 PPT 指令回执。

### 现场 ASR 慢点采样

- 同一 CUDA 会话预热后先回放 15 次，再分别停 10、60、120 秒恢复回放。恢复批次各 15 次，最大耗时分别为 49.3、61.7、49.8 ms，转写一致。这覆盖短时闲置恢复。历史上约 43 分钟的录音空档和当时的 GPU 状态仍需要现场对照。
- SenseVoice 达到 100 ms 时记录模型、provider、线程、会话年龄、距上次推理完成的间隔、音频长度、特征帧数，以及模型锁等待、准备、前端、编码解码和总耗时。排队导致超过目标时另记 executor 等待。诊断行记录毫秒时间和线程号便于对齐，省略文本和音频。
- 现场复演需由开发副本加载本次合入的版本。识别日志里的 `SenseVoice latency` 与 `ASR executor latency` 可区分模型阶段和任务等待。相同时间窗口用下面的命令采集 GPU 指标，以识别日志中的 `completed_unix_ms` 转换为本地时间对齐。

```powershell
nvidia-smi --query-gpu=timestamp,index,pstate,clocks.sm,utilization.gpu,memory.used,temperature.gpu --format=csv,nounits --loop=1 --filename=logs/sensevoice-field-gpu.csv
```

- 闲置回放原始数据为 `logs/sensevoice-cuda-idle-20261212-003503.jsonl`。慢点日志为采集证据，CUDA 连续慢推理切换阈值与演示动作判定沿用现有逻辑。
- 日志改动后用 CPU INT8 回放 8 秒样本，超标样本正确输出各阶段耗时且文本保持一致。CUDA 另回放 48 次 0.7–8 秒样本，P95 为 46.5 ms，最大 47.1 ms，文本均与预热结果一致。

### FSMN 断句移到 CPU

- 12 月 10 日的另一轮现场记录显示，同一 CUDA 会话装载约 12 小时后，开讲初段 ASR 中位耗时仍约 63–64 ms，随后随该轮收音增加到 241 ms。此前的独立回放已覆盖会话年龄。此次复诊补查现场区别，确认 FSMN 每 100 ms 处理一次音频，而 FunASR 1.3.1 缺省使用 CUDA，并在每次 GPU 推理后释放 PyTorch 空闲显存缓存。
- Windows 系统日志显示，12 月 11 日 16:04:01 发生过一次 NVIDIA 显示驱动超时恢复（Display 4101）。识别进程于 16:08 重新启动，接下来约 20 分钟的 ASR 中位耗时为 69 ms。18:40 至 19:19 末没有 TV1/TV2 网页预览请求，各 10 分钟的 ASR 中位耗时仍有 746–798 ms。现场画面输出、显卡占用和驱动状态仍需同步测量。
- 对同一源码、模型和输入做 CPU/CUDA 对照。四位角色的 24 条既有 WAV 及模型自带示例共 25 条，两种设备产生的 130 个开始和结束点逐项一致。1,803 帧中，默认 CUDA 路径每帧调用一次缓存释放，CPU 路径共 0 次。缓存释放 P95 为 0.29 ms，最长 0.86 ms。 [PyTorch 缓存说明](https://docs.pytorch.org/docs/stable/notes/cuda.html#memory-management)
- 与 SenseVoice、ERes2NetV2 并发时，改用 CPU 后 FSMN 帧处理 P95 从 18.1 ms 降到 8.2 ms。7.96 秒 ASR 的 P95 从 80.4 ms 降到 75.4 ms，各设备的转写一致。明确让 FSMN 在 CPU 执行，给本机导播和两路识别留出更多 GPU 调度空间。原现场的 700–800 ms 延迟仍需复现时的分段日志才能定位。
- 另用旧 CUDA 断句路径加速处理 20,000 个 100 ms 音频帧，约 334 秒跑完，同时执行 1,000 次 SenseVoice 和声纹推理。SenseVoice 最大为 96.1 ms，结束前各窗口的驱动可用显存稳定在 5,888 MiB，未复现现场退化。
- 原始对照数据位于 `logs/sensevoice-fsmn-device-ab-20261212.jsonl`、`logs/sensevoice-fsmn-cache-boundaries-20261212.jsonl` 和 `logs/sensevoice-fsmn-cuda-accelerated-replay-20261212.jsonl`。新版启动收音时会输出 `FSMN-VAD loaded on CPU`。

### 四位讲者录音与跳页回执

- 从全栈、数据、智能体、模型的既有录音各取一段，通过录音回放适配器送入真实的音轨、FSMN、识别和跟页代码。导播端使用独立的模拟原生文稿并记录动作回执。临时数据库和模拟文稿位于开发副本，现场服务照常运行。
- 单音轨的四次正常跟页均收到成功回执，前三次通过 Paraformer 流式匹配，第四次由 SenseVoice 断句后补判。启用四音轨后，四段话依次从各自的音轨输入，也都收到成功回执，当前多音轨路径在断句后匹配。两种配置每次完整语句最多提交一次跳页。
- 临时把测试声纹阈值调到 1.01，三条回放均被声纹拒绝。从第 1 页直接念第 4 页的词时停在第 1 页，仍可念第 3 页的完整词跨过一页。导播手动回到第 1 页后，开场词再次翻到第 2 页。11 个场景通过，本次使用的为模拟脚本和回放音频。
- 正式脚本第 27 页的「各位评委」在数据和智能体的录音中都出现。在相同页码条件下，两条录音都可以通过短词触发同一页。临时换成「为何选数据飞轮」后，数据讲者的录音停在原页，智能体讲者的录音由 SenseVoice 命中并取得成功回执。可在排练中复测这句后再更新正式脚本。
- 对开发副本保存的 156 条训练录音按实际脚本筛查完整锚点，有 16 个锚点在录音转写中出现。「各位评委」出现在全栈、数据、智能体三位讲者的录音里。「为何选数据飞轮」在智能体讲者的录音中出现一次。录音主要用于训练声纹，因此出现次数可用来定位重复措辞，不能作为正式台词的识别通过率。扫描记录位于 `logs/ppt-all-recorded-anchors-20261212.jsonl`。
- 只读载入完整正式脚本，用全栈讲者的原有录音截取「专注手语翻译」「开始工作」两段，模拟文稿依次从第 1 页到第 2、3 页。再回到第 1 页，调高测试阈值至声纹拒绝，直接说「开始工作」仍到第 3 页，再回翻说「专注手语翻译」也能到第 2 页。四个动作均有独立的成功回执。
- 记录位于 `logs/ppt-four-role-replay-20261212.jsonl`、`logs/ppt-shared-phrase-replay-20261212.jsonl` 和 `logs/ppt-opening-anchors-replay-20261212.jsonl`，本机复现脚本为 `logs/ppt-four-role-replay.py`。真实收音、投屏和长时 CUDA 延迟仍需现场复演。

### 历史短句延迟对照

- 重新按现场日志中的 `Server audio` 与 ASR 单段结果对应。保留标称至 1.5 秒且只有一条转写的录音段，16:08–16:30 的 ASR 中位为 46 ms（25 段），18:20–19:21 为 751 ms（180 段）。同期声纹中位分别为 53 和 41 ms。找到两条转写文本相同、标称时长均为 2.3 秒的录音，分别耗时 42 和 721 ms。计时从旧版 ASR 工作线程开始调用转写时启动，执行器排队和等待声纹结果都在这个计时之外。原始波形和当时的模型内部分段耗时未保存。
- 用同一条录音裁出 1.3、2.0、2.3、4.0 和 7.96 秒五种输入，在 `CPUExecutionProvider` 分别对 FP32 和 INT8 编码器预热后重复各 20 次。2.3 秒输入的 FP32 P95 为 87.3 ms，最大 88.8 ms，INT8 P95 为 46.5 ms，最大 47.6 ms。7.96 秒输入的 P95 分别为 209.1 ms 和 115.6 ms。两种编码器在五种输入上转写一致。
- 本次普通 CPU FP32 推理的短句耗时远低于现场慢句。历史延迟仍需复现时取得模型锁、前端、编码解码及 GPU 指标才能归因。记录位于 `logs/sensevoice-history-matched-slow-20261212.json` 和 `logs/sensevoice-cpu-fp32-compare-20261212.jsonl`。

### 2026-12-12 新版在场跟页复演

- 开发工作室 18:09 启动，日志确认 SenseVoice 使用 CUDA、FSMN 断句使用 CPU、原生 PPT 后端、两页窗口和单路开放麦克风。操作员确认电视页码，全栈、数据、模型、智能体分别测试了实际讲话的跟页。此处验证的是四位讲者经过当前现场收音的结果。
- 全栈的「专注手语翻译」在 18:53:27 流式先行到第 2 页。18:53:36 导播确认从第 2 页回到第 1 页，18:53:45 原词从句尾识别再次翻到第 2 页。18:55:29「开始工作」翻到第 3 页，ASR 和声纹分别为 64、43 ms。数据讲者的「图像处理」于 18:56:56 流式先行到第 14 页。上述动作均有成功回执。
- 19:05:50 全栈讲者先触发第 19 页。Paraformer 命中「自检完成」并收到 `OK`，SenseVoice 随后转写为「自己完成」，声纹正确归属全栈（0.5885）。19:08:04 手动回到第 18 页后恢复等待该锚点，19:08:10 模型讲者说「设备自检完成」，SenseVoice 完整命中并收到 `OK`，声纹正确归属模型（0.5351）。当前台词只按关键词触发，因此这次提前翻页应通过排练用词解决。建议先用「设备自检完成」作第 19 页的更完整候选词，再对照全栈引导语和模型正式台词。复演期间未修改正式脚本或声纹。
- 智能体讲者的「智能体场景适配」于 19:08:26 流式先行到第 28 页。监督进程记录的回执日志比 SenseVoice 完成日志早约 445 ms，后者有约 258 ms 花在编码解码。第一轮电视第 2 页、第 3 页及三位讲者的目标页均经现场确认。同期另有一条 19:04:27 的 TV2「看大屏幕」回执 `completed`，归属全栈并指向 `win_1`。
- 18:25 至 19:08:28 的 292 条识别记录中，ASR 中位 70 ms，P95 221.3 ms，最大 296 ms，99 条达到或超过 100 ms。96 条慢点分段记录中，锁等待均记录为 0.0 ms。最慢记录的前端为 7.3 ms，编码解码为 288.7 ms。统一的 100 ms 单句目标在真实负载下仍待达到。历史 700–800 ms 未复现。该轮 GPU 文件只覆盖到 19:00:54，后半场缺同步遥测。详见 `logs/2026-12-12_18-09-03.log` 和 `logs/director-stack/supervisor.log`。

### 现场桌面负载下的 SenseVoice 对照

- 同一识别进程在 19:20:13 转写 5.4 秒录音，工作线程记录为 371 ms。模型内分解为 12.7 ms 特征前端、356.3 ms 编码解码，模型锁等待 0.0 ms。19:25 后的观察窗口没有识别结果，延长现场进程的运行时长本身无法替代复演。
- 现场导播与画面照常运行，独立进程按轮次交替回放 CUDA FP32 与 CPU INT8，同一批四位讲者录音按长度配对。1.3–3.0 秒的 96 次 CUDA 短句 P95 为 177.1 ms，其中 20 次达到或超过 100 ms。CPU INT8 的 96 次 P95 为 80.5 ms，最大 88.8 ms。两组同一模型的重测文本一致，两个模型间 14 段中有 2 段文字差异。7.96 秒样本的 CPU INT8 八次全部超过 100 ms。最短的 1.3 秒录音在新 CUDA 会话里八次耗时 30.8–217.4 ms，现场这类较短尖峰可在新会话中复现。
- 按结束时刻对齐可用的 1 秒 Windows GPU 引擎样本。47 次对齐的独立 CUDA 回放中，慢组（10 次）与其余组（37 次）的导播 3D 利用率中位分别 12.7% 和 5.3%，同适配器的 RustDesk 3D 中位分别为 4.24% 和 2.33%。该采样是时间窗相关性，不能单独归因某个进程或历史 700–800 ms。计数器在回放进程退出时返回了无效样本，统计仅用此前写入的有效记录。
- 对 CUDA 显存扩展策略 `kNextPowerOfTwo` 与 `kSameAsRequested` 做两轮配对回放，反转两会话的创建顺序与音频顺序。每种设置共 224 次，低于 100 ms 的分别为 205 和 207 次，P95 分别为 143 和 139 ms。第一轮新策略的长句优势在反向复测中消失。两种设置在 14 段输入上转写一致。[ONNX Runtime CUDA 参数](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#arena_extend_strategy)
- ONNX Runtime 1.23.2 对同一段 1.3 秒录音做 48 次算子跟踪，8 次超过 100 ms。慢组在最后一个算子事件之后到 `model_run` 结束的间隔中位为 105.9 ms，其他 40 次为 1.3 ms。最慢的一次内部图执行记录约 52.8 ms，图执行结束后到返回又经过约 139.0 ms。CUDA EP 在运行结束阶段会同步计算流，因此这个间隔可能包括前面入队的 GPU 工作。跟踪输出没有 CUDA 内核级事件。[ONNX Runtime 1.23.2 CUDA 结束处理](https://github.com/microsoft/onnxruntime/blob/v1.23.2/onnxruntime/core/providers/cuda/cuda_execution_provider.cc#L421-L435)
- 固定上述 1.3 秒录音，交替使用普通阻塞调用和设备内 I/O Binding，各跑 32 次。普通调用有 4 次超时延目标，最长 181.0 ms。第二组把提交、显式同步和回拷拆开，5 次慢样本的各段中位分别为 9.0、157.1、1.2 ms，其余 27 次分别为 9.3、16.2、0.7 ms。两组所有输出张量逐元素一致。该实验把已复现的尖峰定位到等 GPU 工作完成，现场历史大幅退化和具体调度原因仍待验证。[ONNX Runtime I/O Binding 性能说明](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#performance-tuning)
- 数据分别位于 `logs/sensevoice-field-backend-ab-20261212.jsonl`、`logs/sensevoice-field-engines-20261212-192718.jsonl`、`logs/sensevoice-field-arena-ab-20261212.jsonl`、`logs/sensevoice-field-arena-reversed-20261212.jsonl`、`logs/sensevoice-field-ort-profile-20261212.jsonl` 与 `logs/sensevoice-field-ort-sync-20261212.jsonl`。

### 第 19 页的触发词与单段阈值

- 全栈在 19:05:48 说「模型已经介绍完毕接下来进行设备的自检」，两秒后流式命中旧锚点「自检完成」。模型讲者在 19:08:10 说的是「设备自检完成」。用正式 34 段脚本的副本固定在第 18 页，逐条回放 12 月 11 日和 12 日两份日志中的 1,778 条带 ASR/VPR 耗时的句尾记录。每条从同一进度开始，覆盖相同词在其他页出现的情况。
- 仅将第 19 页锚点加长为「设备自检完成」，保留默认阈值 0.65，句尾会匹配 5 条，包括全栈在 19:05:48 的引导语。该段阈值单独设为 0.95 后，仅模型的完整六字匹配。将当天已知的流式命中片段「自检完成」单独送入流式路径，也不会翻页。日志只记录了命中的流式锚点，未保存当时的整个字幕。
- 这组设置适用于模型讲者已经在现场说成功的六字台词。12 月 11 日的「自检完成全部」在该设置下无法触发，采用时需一起统一讲稿，让模型说全六字，全栈引导时避开整句。实验未改动现场脚本或声纹。回放数据位于 `logs/ppt-p19-transcript-audit-20261212.jsonl`。
- 0.95 仍是相似度阈值。程序允许长词的各字按顺序出现在句子里，单独输入「设备还没自检完成」也会得到匹配。引导语可用「接下来请模型同事介绍」，模型再说「设备自检完成」。
- 另复现了两句近似转写中间插入无关句、超过 15 秒后仍然自动确认的缺陷。修复后只累计同一页、同一版脚本的相邻句尾，按既有的 15 秒期限核对分数。人工操作会中止累计，重新同步时在加载新脚本前清除旧提示。该缺陷可在断句后造成误翻，本轮 19:05:50 的提前翻页来自流式完整命中。
