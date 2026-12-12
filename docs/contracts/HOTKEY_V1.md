# Windows 发送端热键协议 v1

设计评审基于 `d07eded`。实现基线为 `develop/h0-isolated` 的 `38e35dc`，包含 12 月 12 日的跟页修复。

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
- 首次启动使用 rcgen 生成自签证书。私钥、证书、设备密钥的 SHA-256 校验值和配置存入独立的 Windows 当前用户 DPAPI 文件。发送端在提交凭据前核对证书 DER 的 SHA-256 指纹。每台设备的随机密钥为 256 位。

### 线上格式

默认不开启监听。选择私网 IPv4 和端口后启用，回环仅用于本机验证。禁止通配地址。每个连接使用 HTTP/1.1 over TLS，Host 必须与监听地址及端口一致。凭据通过 `X-Hotkey-Device` 和 `Authorization: Bearer …` 传入，禁止查询串、浏览器 Origin、Cookie 和跳转。请求体为 UTF-8 JSON。

| 接口 | 内容 |
|---|---|
| GET /hk/v1/config | 当前设备的 source_id、bindings 及下行状态。每个绑定含 id、modifiers、vk、action，切源时还含 source_id。修饰位为 Alt 1、Ctrl 2、Shift 4、Win 8。F12 保留，字母及数字须带修饰键。 |
| GET /hk/v1/state | boot_epoch、version、server_ms、last_seq、program_manual_generation。加 X-Hotkey-Request 请求头可查本设备近期回执 receipt。 |
| POST /hk/v1/registration_report | boot_epoch、version 和全部 keys。各项含 id、registered、error。注册成功的 error 为 0。 |
| POST /hk/v1/action | 除上述请求字段，还须带 boot_epoch、issued_ms、version、binding_id。动作和目标必须与绑定一致。切源须带 expected_manual_generation，其他动作省略。 |

按键时间由最近一次状态回包的 server_ms 加本机经过的毫秒数估计。过期或未来的时间不执行。发送端重启后读取 last_seq 再递增。导播重启后必须重新同步 boot_epoch。每个设备保留最近 128 次按键的原请求和回执，导播台保留 200 条按键事件。请求一旦派发给 COM 或 HTML，超时结果只能标成 unknown，不自动重放。

热键暂停只作用于 TV2、TV3。语音客户端通过原有识别凭据在回环 POST /api/control/watch 等待变更，再单独取得新围栏。通知不授予执行权。HTML 页须明确回报 supports_steps 和有效 step，热键命令禁止使用按键模拟兜底。

## 4. 导播台接口

仅本机操作员可用。独立 Director 使用下表的路径。一体台通过同源 Cookie 和已解锁的导播会话访问，将前缀 `/api/hotkeys` 替换为 `/api/director/hotkeys`。两边均禁止缓存，写入不自动重试。

| 操作 | 路径 | 请求和回执 |
|---|---|---|
| 查看 | GET /api/hotkeys | 当前监听配置、实际监听状态、候选地址、指纹、设备、注册情况和最近按键记录，无密钥 |
| 监听 | PUT /api/hotkeys/listener | enabled、bind_ip、port。网卡丢失后需显式重新启用 |
| 配对 | POST /api/hotkeys/devices | name、source_id、可选 allowed_ip。仅此响应包含设备密钥。完整配对对象为 device_id、host、port、fingerprint、secret |
| 配置 | PUT /api/hotkeys/devices | device_id、version、name、source_id、可选 allowed_ip、bindings。设备版本过期返回 config_changed |
| 吊销 | POST /api/hotkeys/revoke | device_id。重新配对会生成新的设备身份 |
| 解除热键暂停 | POST /api/hotkeys/resume | 空对象。保留其他锁和急停状态 |

上限为 32 台设备，每台 32 组快捷键。四秒没有成功认证的请求即显示离线。工作台首页的在线计数和最近一条按键从既有控制状态读取，展开设备面板才请求完整记录。配对信息在面板收起、切换页面、锁定或超过两分钟时清除。已经复制到系统剪贴板的内容由操作员清除。

每次成功配对后没有默认按键。Win32 注册冲突的错误号为 1409。仅更新 IP 或端口时，发送端可以保留原指纹和授权。更换证书须由导播台重新配对。HTML 自定义演示应提供 `__pptStep(direction)` 和 `__pptStatus()`，异步动画应在状态可读时完成 Promise。缺少有效步数的成功回执按结果未知处理。

## 5. 实施切片（Windows）
1. 契约文档 `docs/contracts/HOTKEY_V1.md` + 负向测试：排序、过期、重复、暂停归属、PPT 回退集合。
2. Director 执行器（S3）+ 锁归属（S4）。
3. 自动闭环（S1、S2）。
4. 时间线修订（S5）+ 修改规则文档。
5. 设备与 TLS 入口（第 3 节）。
6. `hongwai-hotkey.exe` C# 程序 + 两个发送程序的拉起逻辑 + 打包脚本。
7. 导播台界面（设备、密钥/指纹显示、绑定、期望绑定与实际注册结果对照、日志）+ 联调：断网、休眠、双设备竞争、真实 PPT/HTML、Python 崩溃后人工控制仍可用。

验收：`python -m unittest discover -s tests/unit -v`、`python tests/diagnostic/test_ppt_logic.py`、`cargo test`（director、director-runtime）、`python -m scripts.h0_startup_smoke`；以上都不等于硬件验收。
