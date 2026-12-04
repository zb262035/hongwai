# 现场硬件验收手册（Slice F3）

状态：**待现场执行，非硬件通过证明**。适用双方 Round 3 APPROVE 的 `docs/MASTER_PLAN_V2.md`。软件单测、协议向量、本机窗口/DPI 生命周期及双进程故障注入是独立证据层；模拟帧、mock COM、合成声纹和本机单屏均不能替代以下七道现场闸门。

## 执行约定与总 Go/No-Go

由操作员与见证人共同记录日期、设备型号、Windows/macOS 版本、驱动、网络拓扑、构建 SHA/DLL SHA-256、每步预期/实际结果和证据路径。证据仅存 `C:/hongwai-next/data/field-acceptance`，发布前脱敏；不得保存令牌、密码、Cookie、凭据库或含令牌的请求/环境转储。下面 PowerShell 命令全部在新目录执行；占位路径应替换为已核验的项目内路径。未经填写阈值、缺少设备或缺少证据一律 Pending/No-Go，不能签为通过。

```powershell
Set-Location C:/hongwai-next
$py = 'C:/hongwai-next-tools/python-env/python.exe'
New-Item -ItemType Directory -Force data/field-acceptance | Out-Null
& $py scripts/generate_compliance_manifest.py --verify
& $py -m unittest discover -s tests/unit -v
& $py tests/diagnostic/test_ppt_logic.py
& $py scripts/run_director_stack.py --check-only
```

所有硬件操作在明确的现场设备测试时段内执行。任何失控切源、错屏、非目标语音触发、鉴权越权、敏感信息泄漏立即 No-Go：急停撤防、停止自动语音、保留脱敏证据；停止本次启动的栈（其前台窗口 Ctrl+C），不要按名称批量杀进程，更不能停止旧服务。恢复上一份已核验的项目内配置/绑定；重新绑定并保持 disarmed，经人工确认后才复臂。七项全通过且合规源码包审核通过方可签署发布 Go。

## 1. 前置安全检查

- 核对当前目录和所有配置/模型/状态/日志路径均属于新工作区；不得链接旧 data/models，不使用旧启动器，不访问或修改 `C:/hongwai-next-rustdesk`，不写入/重启/安装到 `C:/hongwai`。旧系统不受影响由现场维护人对照既有监控确认；本手册不对旧目录运行采集或迁移命令。
- 迁移只能接收维护人已交付的新目录内一致性快照；先停本次新栈，保留新目标离线备份。快照必须有 SQLite 一致性与声纹配套证据；不要把在线 DB 单文件复制当成快照。先在演练目标迁移、回滚，再操作正式新目标。

```powershell
# 快照由维护人提前交付到此位置；缺失则停止，不从旧目录自动获取。
& $py scripts/migrate_from_legacy.py --source-dir C:/hongwai-next/data/field-snapshot --target-dir C:/hongwai-next/data/migration-drill --dry-run
& $py scripts/migrate_from_legacy.py --source-dir C:/hongwai-next/data/field-snapshot --target-dir C:/hongwai-next/data/migration-drill
# 从迁移报告取得 rollback_snapshot_dir，保留整个回滚包并替换下面占位路径。
& $py scripts/migrate_from_legacy.py --rollback C:/hongwai-next/data/migration-drill/rollback_snapshots/REPLACE_WITH_REPORT_ID --target-dir C:/hongwai-next/data/migration-drill --dry-run
& $py scripts/migrate_from_legacy.py --rollback C:/hongwai-next/data/migration-drill/rollback_snapshots/REPLACE_WITH_REPORT_ID --target-dir C:/hongwai-next/data/migration-drill
# 演练通过后，停新服务，再对新正式目标执行相同快照流程。
& $py scripts/migrate_from_legacy.py --source-dir C:/hongwai-next/data/field-snapshot --target-dir C:/hongwai-next/data --dry-run
& $py scripts/migrate_from_legacy.py --source-dir C:/hongwai-next/data/field-snapshot --target-dir C:/hongwai-next/data
```

Go：dry-run/迁移/回滚均成功，报告 SHA-256、用户/声纹一致性匹配，回滚后演练目标与迁移前相同（原不存在的项目恢复为不存在）。No-Go：WAL/一致性/路径检查失败；不得绕过。回滚：停新栈，对正式迁移报告中的回滚包运行同样 `--rollback ... --target-dir C:/hongwai-next/data`，核验恢复清单后才重启新栈。

## 2. P0 无线画面与 1→2→4 路接收实测

准备真实 Windows 与 macOS 无线发送电脑，局域网屏幕共享授权；记录 Wi-Fi 频段、RSSI、信道与丢包。只发送屏幕，不启用键鼠、剪贴板、文件、终端、RDP、摄像头注入。上游完整客户端仅作内部诊断参考，不当成最终精简发送产品。远端 `remote_display` 与本机物理 `device_path` 分开登记。

```powershell
# 使用已构建、已核对 ABI 的定制 DLL；不存在则 No-Go，禁止静默 mock。
$env:HONGWAI_RUSTDESK_DLL = 'C:/hongwai-next/rustdesk-p0/target/release/librustdesk.dll'
$env:HONGWAI_RUSTDESK_PROFILE_DIR = 'C:/hongwai-next/data/field-rustdesk-profile'
Get-FileHash $env:HONGWAI_RUSTDESK_DLL -Algorithm SHA256
& $py scripts/run_director_stack.py --receiver-backend rustdesk --com-mode live --preload-models
```

在 `http://127.0.0.1:35890/director.html` 以现场安全渠道登录并添加来源（凭据仅录入受控界面，不写命令/证据）。每路发送 1920×1080、30fps 时间码/滚动细字/运动测试图。先 Windows 单路，再 macOS 单路，再混合 2 路、4 路，每档至少 10 分钟；同源同时供 TV1/TV2，核对单连接/单解码复用证据。逐来源记录 `HONGWAI_P0_VIDEO` 和 `HONGWAI_P0_STREAM`（它们是日志前缀，不是开关）、帧龄/消费者/会话数；计数不能证明面板显示或逐帧帧率。使用高帧率相机同时拍发送时间码和电视求端到端 p50/p95/max，记录实际呈现 fps、CPU/GPU/显存、掉帧和温度。

每档断网 10 秒后恢复，重复 3 次，核对新 epoch 拒旧帧、显式 stale/断开告警、恢复后无错误来源。现场建议签字预算：每路实际呈现平均 >=29fps（30fps 测试源）、p95 延迟 <=500ms、CPU/GPU 持续利用率各 <=80%、恢复网络后 <=10s 恢复；开测前可按会场需求签署更严预算。不得测后放宽预算来通过。

Go：各档和双平台均满足预算，1080p 细字可辨、无持续花屏/旧帧/连接泄漏。No-Go：任何档不满足或无法归属指标。若 4×1080p30 的瓶颈经性能采样证实是 CPU 合成占满预算，登记触发可选 **Slice B4（GPU 着色器合成 / NV12 直出）**，实施后重跑本闸门；不能用 B4 计划抵消失败。回滚：撤防，移除故障来源，降回已验证路数作人工演示；该降级不算四路验收通过。

## 3. 三台物理电视 + 操作屏输出绑定与热插拔

Windows 设置为四屏扩展，贴实体标签 TV1/TV2/TV3/Operator。登录 Director 后在浏览器开发工具控制台执行下列同源只读请求（不要导出网络日志/请求头）：

```javascript
await (await fetch('/api/outputs/physical', {credentials:'same-origin'})).json()
```

核对 **GET /api/outputs/physical** 返回的 Windows DisplayConfig `device_path`，通过 `/director.html` 绑定向导逐个显示测试图并确认实体目标，保存绑定。不得按 DISPLAYx 序号、远端屏幕 ID 或相同 EDID 推测目标。TV1 组合、TV2 独立切源；操作屏浏览器最小化 2 分钟，再关闭 2 分钟，实屏核对两台原生窗口持续更新。重开浏览器核对绑定持久化。

依次对每台电视拔出 HDMI/DP，等 10 秒后插回，重复 3 次；同时做分辨率/DPI 变更。Go：缺失/歧义立即进入 **PendingRebind** 显式告警，绝不静默漂移到另一电视或操作屏；其余电视继续工作，人工核对路径后显式重绑恢复。No-Go：错屏、无告警、浏览器关闭导致原生输出停止。回滚：撤防，恢复线缆与原分辨率，使用绑定向导重新逐台确认；不能按新的屏幕序号自动覆盖旧绑定。

## 4. TV3 演示控制：真实 PowerPoint COM + 独立 HTML 演示窗

阅读 `docs/ppt-control.md`。使用栈的 live COM 模式；`scripts/ppt_com_worker.py --mode live` 由 Director 以持久 STA 子进程管理，不要在终端手工发送未定义 RPC。准备并保存项目内 `.pptx`（至少三页，第二页有两步动画）；在 TV3 面板显式选择 native 后端并绑定完整路径/放映窗口。执行 next/prev/goto 和动画两步，见证页码与动画步各自正确；在不同 DPI 的 Operator/TV3 间验证物理像素定位。打开同名不同路径文稿、未保存文稿及多放映窗，验证歧义/不匹配拒绝，不能误控其他文稿。超时回执 unknown 时先观测再操作，禁止盲重试非幂等 next。

将带 `static/ppt-bridge.js` 接入的已核验演示材料放入 `data/decks`，在独立浏览器窗口打开 `http://localhost:35891/` 下对应入口。控制台保持 `http://127.0.0.1:35890`；不同主机实现 Cookie 隔离，单纯换端口不隔离 Cookie。显式切换 HTML 后端并绑定 deck_id，专用 `bridge_token` 仅通过安全渠道交给演示桥，在 WS 首帧认证，绝不放 URL/命令/验收材料。

检查 Cookie 面板：操作台 Host-only Cookie 不发送给 localhost；演示静态服务不反射/记录 Cookie、无控制 API。在演示页开发工具运行（不含令牌）：

```javascript
// 在 Network 中核对响应为 403；CORS 限制可能令 fetch 本身抛出异常。
await fetch('http://127.0.0.1:35890/api/outputs/physical', {credentials:'include'})
```

执行 HTML 翻页，核对 deck_id/action_id 专用 ACK，错 deck/错 action ACK 不可推进进度；断开演示 WS 后指令冻结/unknown，真实 PPT 不得收到任何回退操作。Go：上述行为及 TV3 DPI 定位全符合；No-Go：错误窗口、跨源控制、无 ACK 却标 completed、HTML 掉线静默回退。回滚：撤防，退出本次演示窗口，明确选择并重新绑定所需后端，保持人工操作直到重验。

## 5. 真实麦克风 500 片段声纹语料标定（P3 Go/No-Go 闸门）

现场按已授权的模型/GPU安排启动识别，先将 **auto_video_mode=shadow**。在已登录 Recognition `http://127.0.0.1:35889` 的同源开发工具执行（沿用 Cookie，不复制令牌）：

```javascript
await fetch('/api/speaker_video/mode', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:'shadow'})})
await (await fetch('/api/speaker_video/bindings')).json()
```

人工核对用户名→source_id 绑定，单独保存评测映射 `bindings.json`（只含用户名和 source_id，无凭据）。用真实会场麦克风采集 >=500 片段，覆盖所有讲者、轮换/短句/打断、非目标说话人、背景噪音和远近距离。保留受控原始录音及独立人工标注；Shadow 日志本身不是 ground truth。构造 `real-corpus.jsonl`：每行含 audio_id、started_at、ended_at、candidate_user、top1_score、top2_score、processing_delay_s、ground_truth_speaker（非目标为 null）、source="voiceprint"、**corpus_kind="real"**。时间来自同一单调时钟，保留真实处理延迟；不得把合成数据改标签当真实数据。

```powershell
& $py scripts/eval_speaker_video.py --input data/field-acceptance/real-corpus.jsonl --bindings data/field-acceptance/bindings.json --output data/field-acceptance/speaker-report.json
```

Go 必须核对 JSON 而非仅退出码：`field_gate_satisfied == true`、`corpus_kind == "real"`、`total_clips >= 500`、`identity_error_rate <= 0.005`（0.5%）、`non_target_switches == 0`、`switch_latency_p95_ms <= 2000`。还要人工核对目标/非目标均有充分覆盖、确有切换与确认，不能利用零切换/空目标的退化语料过闸；记录 miss_rate 和原始标签复核结果。全部满足且见证人签字后，才将同一 PUT 请求的 mode 改为 `live` 并以新鲜语音验证切源。No-Go：任一不满足，保持 shadow 或 off；重新采集/标定，禁止调低现场门槛。回滚：PUT mode=off、急停撤防并手动切源；复臂/解锁不得重放旧提案。

## 6. 真实串口红外发射与人工优先急停边界

使用测试接收设备/安全 IR 指令，先确认真实串口号、波特率和实物响应；记录不含用户秘密的发送时序。不启动旧串口测试或争抢旧服务端口。

```powershell
$env:HONGWAI_MODE = 'stack'
# 先 Ctrl+C 停此前新栈，避免端口冲突，再启动本次现场栈。
& $py scripts/run_director_stack.py --receiver-backend rustdesk --com-mode live --preload-models
```

核对默认 **disarmed**，自动 IR/切源提案不可执行；人工动作经单一权威路径执行。按控制台明确复臂，触发一条语音 IR，见证串口字节发送和实物响应。分别在排队/等待执行阶段和正在发送阶段按人工急停，记录 fence/回执与实物时间线。Go：所有未入执行态自动提案被阻断；**已进入串口发送窗是不可逆提交点**，急停不能收回已发字节，必须如实记录 completed/unknown 等结果，禁止宣称物理撤销或盲重试。人工锁期间自动切源不生效，解除锁及复臂后旧提案失效，只有新鲜证据才可能切源。

No-Go：撤防后未提交提案仍发送、旧切源重放、无回执却标成功。回滚：保持撤防，停止本次新栈，必要时由现场操作员隔离测试发射器；用实体遥控恢复设备，核对队列/fence 清空后重验，不能靠重发补偿未知结果。

## 7. 8 小时稳定性压测与全流程彩排

沿用第 6 项完整双服务栈，确认 HONGWAI_MODE=stack、真实 DLL 和 COM，自动动作仅在前述闸门通过后复臂。完整 8 小时交替四路接收、TV1 布局、TV2 切源、TV3 PPT/HTML、语音与人工接管、每小时断网恢复和单电视热插拔。记录开始/结束时间，任务管理器记下本次 Director/Recognition PID；每分钟采样内存与句柄（只填本次 PID）：

```powershell
# 在第二个 PowerShell 窗口填写本次新栈 PID，不得按进程名匹配旧服务。
$directorPid = 0 # 替换为已核对的 Director PID
$recognitionPid = 0 # 替换为已核对的 Recognition PID
if ($directorPid -le 0 -or $recognitionPid -le 0) { throw 'Fill verified new-stack PIDs first' }
1..480 | ForEach-Object {
  Get-Process -Id $directorPid,$recognitionPid -ErrorAction SilentlyContinue |
    Select-Object @{n='sample_time';e={Get-Date -Format o}},Id,WorkingSet64,PrivateMemorySize64,HandleCount,CPU |
    Export-Csv C:/hongwai-next/data/field-acceptance/soak.csv -Append -NoTypeInformation
  Start-Sleep -Seconds 60
}
# 故障注入前再次核对 PID 路径/启动时间，只杀本次 Recognition。
Get-Process -Id $recognitionPid | Select-Object Id,Path,StartTime
Stop-Process -Id $recognitionPid -Force
```

Recognition 强杀时，持续拍摄电视输出并连续执行 Director 手动切源/布局/翻页；记录操作响应、帧连续性、自动撤防时间和监督器重启。每次重启后重新核对 Recognition PID，更新采样对象。Go：Director 手动控制和输出无中断；Recognition 恢复后仍 disarmed，旧 session/fence 提案拒绝，时间线重同步；自动功能只经人工复臂恢复。观察日志轮转（默认 `logs/director-stack`），无令牌泄漏；必须实际发生轮转才能验该项，未发生则补做足量受控日志负载，不伪造轮转文件。

开测预算：8 小时无非预期崩溃，稳定预热后末小时内存/句柄均值相对首小时增长 <=10%，无持续单调泄漏，资源不超过第 2 项签署预算；人工操作 p95 <=500ms，输出无可见停顿。记录采样缺口、故障时间和恢复时长，不隐藏失败。No-Go：超预算/输出中断/自动复臂/日志泄密/重连资源泄漏。回滚：急停并停止新栈，保留脱敏诊断与前一版配置，修复后重新完成完整 8 小时，不能拼接失败场次。

## 验收签署与发布资料

逐闸门填写：执行人、见证人、时间、构建 SHA、证据路径、测量值、Go/No-Go/Pending、回滚演练结果。最终状态取最差项。硬件未执行时继续标 Pending；软件全绿不自动升级现场状态。

```powershell
& $py scripts/generate_compliance_manifest.py
& $py scripts/generate_compliance_manifest.py --verify
& $py -m unittest tests/unit/test_compliance_manifest.py -v
```

发布包必须附 AGPL-3.0 许可证/版权声明、完整 rustdesk-p0 + libs/hbb_common + director + director-runtime 对应源码、相对基线补丁、锁文件和可复现构建说明及所需源码获取/网络交互源码提供机制。**动态加载 librustdesk.dll 不规避 AGPL-3.0 义务**。清单不是源码包，也不是法律或硬件验收证书；分发前单独核对实际包与源码/通知义务，禁止包含凭据库或运行令牌。
