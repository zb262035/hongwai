# 发送端热键硬控 — 设计 v2（grill-me + Codex 两轮评审定稿）

Codex 评审会话：`01a25f75-0227-7803-9bf6-13c3d0677e4d`。实现基线：主仓库 `C:/hongwai-next`（`develop/h0-isolated`，`d07eded`）。

## 1. 产品决策
| # | 决策 |
|---|---|
| D1 | 动作：TV2 切到指定来源（界面显示来源名，内部存稳定的 `source_id`）、TV3 **上一步/下一步**（与翻页笔一致，含动画；HTML 演示不支持动画步进就拒绝并在导播台提示）、热键暂停/恢复自动 |
| D2 | 手切不停自动：按键后的下一句话照常自动；保护期参数默认 0 |
| D3 | 任何已配对设备都能切**任意**来源（由别人帮正在演示的人切，不露馅） |
| D4 | 发送端运行时**完全无感**；结果只在导播台日志显示（设备、按键、结果、原因） |
| D5 | 通道：独立热键程序 → 局域网 **TLS**（自签证书 + 证书指纹固定），不走 RustDesk 反向通道 |
| D6 | 身份：每台设备一把 ≥128bit 随机密钥（导播台显示一次，连同证书指纹在发送端录入一次，发送端用 DPAPI 保存，导播机加密保存）；关联稳定的 `source_id`；IP 校验做成可选，默认关闭 |
| D7 | 配置：只由导播台统一下发（本地覆盖放到二期）；**不设默认键**；注册结果回报导播台 |
| D8 | 并发：**带前提条件** —— 按键带上设备看到的 `program_manual_generation`；期间有别人手切过就拒绝（`stale_view`）。自动切源不推进这个代次，所以自动刚切过不会导致手切被拒 |
| D9 | 网络：切源可以用同一请求 ID 在 1 秒内重试；上一步/下一步**绝不重试**；导播机侧每个按键 1 秒有效期，超时丢弃；超时结果记为 `unknown`，可查询 |
| D10 | 暂停：热键暂停单独记录（`hotkey_pause`），任何设备都能恢复热键暂停，但解不开导播台锁和急停；导播台可以解除一切；设备不能 arm |
| D11 | PPT 往回退（按 `(页, 步)` 判断）时，把新位置之后的关键词重新启用；往前翻保持现状 |
| D12 | Windows：独立的 `hongwai-hotkey.exe`（按会话命名的 Mutex 保证单实例），两个发送程序只负责在它没运行时拉起；`RegisterHotKey(MOD_NOREPEAT)`。macOS 放到下一期 |

> [!WARNING]
> D11 改动了"进度只进不退"的硬规则，D5 新增了"发送端 → 导播机"的控制方向（导播机控制发送端仍然禁止）。两者都要同步修改 AGENTS.md、VIDEO_PIPELINE.md、ppt-control.md 及相关回归测试。

## 2. 控制语义修复（不做这些，热键就不算真正的硬控）
- **S1 同讲者恢复**（`app/control/speaker_video.py`）：`_applied_*` 缓存带上 generation；generation 变化就让缓存失效；只接受采集时就冻结了新 generation 的证据；旧回执只有在仍属当前代次时才能写回缓存。
- **S2 围栏刷新**（`listen_manager.py` + `director_client.py`）：新增 Director → 识别端的代次变更通知（带 boot_epoch 和 generation，断线后重新同步），唤醒 `_fence_refresher_wake`。刷新完成前结束的音频照旧拒绝，不承诺最多只丢一句。
- **S3 执行通道**（`domain_api.rs`）：Program 和 Presentation 各一个有界 FIFO 执行器；manual 最多等 800ms，到期就取消、绝不再执行；manual 排队期间（`manual_pending`）禁止 auto 插队；已经交给 COM/HTML 的 auto 不撤销；TV2 select 也走这个执行器。不要先调用 override，否则 generation 会多加一次。
- **S4 暂停归属**（`control_authority.rs`）：用 `locks: {operator, supervisor, hotkey_pause}` 取代单一的 `locked: bool`；`resume_auto(scope)` 只清除自己范围内的锁。
- **S5 时间线修订**（`presentation_manager.py`）：引入 `timeline_revision`（回退、脚本重载、重新开始、换 deck/backend 时都 +1）；匹配时冻结 revision，`commit_hit` 在锁内再校验一次；按段保存消费状态（或者正式约束段按 `(page, click)` 排序）；回退只由确认过的实际 `(page, step)` 观测触发；step 不可用时冻结重锚；同时清掉 near-miss 和待确认状态。

## 3. 热键协议（LAN）
- 新文件 `director-runtime/src/hotkey_ingress.rs` 和 `hotkey_devices.rs`：独立的 TLS 监听器（默认 35892，只绑定导播台配置的网卡 IP；IP 丢失就不可用，绝不回退到 0.0.0.0），**只**挂载：`POST /hk/v1/action`、`GET /hk/v1/config`、`GET /hk/v1/state`（当前 manual generation，供 D8 使用）、`POST /hk/v1/registration_report`。
- 请求字段：`device_id`、`request_id`、设备单调 `seq`、`action ∈ {select_source, step_prev, step_next, pause_auto, resume_auto}`、`source_id?`、`expected_manual_generation?`。服务端自己构造 manual proposal，不接受客户端传任意 target 或 desired_state；拒绝未知字段和重复键。
- 去重：同一 `(device_id, request_id)` 返回原回执；`seq` 小于等于已记录值且摘要不同就拒绝；去重记录有界保存；重启换 epoch。
- 防护：认证前限流、全局连接上限、单设备速率限制；吊销设备会让它尚未派发的命令全部失效。
- 证书：首次启动时生成自签证书并加密保存；导播台显示 SHA-256 指纹。依赖 `rustls 0.23`、`tokio-rustls 0.26`、`ring`，本机离线缓存里已有（证书生成方式待定：用 .NET/PowerShell 生成，或补充 rcgen）。

## 4. 实施切片（只做 Windows，约 10–14 人日）
1. 契约文档 `docs/contracts/HOTKEY_V1.md` + 负向测试：排序、过期、重复、暂停归属、PPT 回退集合。
2. Director 执行器（S3）+ 锁归属（S4）。
3. 自动闭环（S1、S2）。
4. 时间线修订（S5）+ 修改规则文档。
5. 设备与 TLS 入口（第 3 节）。
6. `hongwai-hotkey.exe` C# 程序 + 两个发送程序的拉起逻辑 + 打包脚本。
7. 导播台界面（设备、密钥/指纹显示、绑定、期望绑定与实际注册结果对照、日志）+ 联调：断网、休眠、双设备竞争、真实 PPT/HTML、Python 崩溃后人工控制仍可用。

验收：`python -m unittest discover -s tests/unit -v`、`python tests/diagnostic/test_ppt_logic.py`、`cargo test`（director、director-runtime）、`python -m scripts.h0_startup_smoke`；以上都不等于硬件验收。
