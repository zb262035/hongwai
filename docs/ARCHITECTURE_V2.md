# 架构与实施规划修订版（V2 — 2026-12-04）

本文件在 `docs/planning-2026-11-16/重构与RustDesk二开方案_复核版.md` 与 `docs/p0/VIDEO_PIPELINE.md` 的基础上，结合 H0/P0 实际进展与代码审阅结论，固化以下关键架构修订与小颗粒度切片路线图。早期规划文档保留作为历史记录；后续实施与验收以本文件为准。

---

## 1. 核心架构修订决策

### 1.1 视频渲染与多屏输出：原生 Rust 合成输出替代 Flutter 多窗口
- **P0 载体定位收窄**：`rustdesk-p0`（带 `hongwai-p0` feature 的完整 RustDesk + Flutter 前端）**仅作为 P0 协议传输、编解码、画质清晰度与 1→2→4 路解码负载的诊断验证工具**，不再投入产品化精力改造 `desktop_multi_window` + `flutter_gpu_texture_renderer` 多窗口布局。
- **P1 导播视频引擎路线**：复用 RustDesk 的 Rust 接收与解码核心（认证加密传输、`SessionPool`、硬解/软解管线），在其解码输出侧直接接入原生 Rust 管线：
  - `SourceRegistry`：稳定 `source_id`、设备别名、连接配置、远端屏幕标识、状态机（`disconnected / connecting / connected / receiving / stale`）。
  - `FrameDistributor`：单来源单连接单解码扇出；每源独立最新帧槽位（`Arc` 缓冲、单调 `frame_seq`、接收时间与掉线 `stale` 判定），慢消费者自动丢旧帧不阻塞解码线程。
  - `LayoutManager`：TV1 归一化矩形、z-order、fit/crop、同源复用、草稿预览与原子 `apply`、配置持久化。
  - `OutputManager` + **原生 Win32 无边框独立输出窗口（D3D11/WGPU 合成）**：独立驱动 TV1（多源自由布局）与 TV2（单源全屏切换）；本地显示器绑定使用 Windows DisplayConfig 设备路径与连接器标识（`DISPLAYCONFIG_TARGET_DEVICE_NAME`），热插拔不匹配进入待绑定态，绝不静默换屏。
- **生命周期解耦**：操作端保留轻量 Web 控制台（由 Director 内置本地鉴权 HTTP+WS 服务承载，渐进升级现有网页前端），与 TV1/TV2 原生输出窗口彻底解耦——最小化、刷新或关闭浏览器控制台不影响任何电视画面输出。

### 1.2 进程拓扑简化：2 进程替代 3 进程
原复核版规划的 3 进程（`Director` + `Recognition` + `PresentationHost`）需要维护跨进程短租约、离线接管锁与 epoch 双向握手，在单机导播场景下复杂度与故障面过高。现修订为 **2 进程拓扑**：

| 进程 | 职责与模块 | 故障隔离与边界 |
|---|---|---|
| **Process 1: Director**（Rust 核心，迁移期先由 Python 验证契约再平滑承接） | 唯一 `ControlAuthority`、视频接收/解码/`FrameDistributor`/`LayoutManager`/`OutputManager`、本地受鉴权控制 API（HTTP+WS）、**HTML 演示 WS 桥**、原生 PPT 隔离调用封装（短职责本机 COM 工作线程/小执行器） | 即使重模型 Python 识别进程崩溃、OOM 或重启，**手动切源、TV1 布局调整与手动 PPT/HTML 翻页全部保持 100% 在线**，且无需跨进程租约或离线锁同步 |
| **Process 2: Recognition**（Python） | 音频采集、VAD、ASR（SenseVoice + Paraformer + KWS）、声纹提取、`SpeakerTracker`、`PresentationManager`（关键词单时间线） | 仅发布 `IdentityEvidence` 与 `ActionProposal`；不转运视频帧、不绕过仲裁直接改写执行态 |

### 1.3 保持不变的业务与安全红线
1. **身份与跟页严格分离**：
   - `PresentationManager` 保留**跨角色合并的关键词单时间线**（按页排序、严格顺序推进、实际页重锚），角色标签仅用于展示。
   - `SpeakerTracker` 仅接受新鲜声纹证据（含 `audio_id`、起止时间、候选分、top1-top2 领先分差、模型版本、证据来源）；**显式禁止**文本救回（`_rescue_speaker`）、30s 旧身份平滑（`_session_smooth_speaker`）或缓存复用触发跨用户切源。
2. **单一演示路由与显式后端**：保留唯一 `PresentationRouter`，显式选择 `native` 或 `html`，未选拒绝动作，HTML 掉线冻结，禁止静默跨后端回退。
3. **方向与非远控红线**：本机只做导播接收/合成/输出，绝不向发送端注入键鼠、剪贴板、文件传输、终端、RDP、端口转发或摄像头控制；远端屏幕标识与本地 HDMI/DP 物理输出标识严格分离。
4. **发送端与 AGPL-3.0 务实边界**：P0/P1 接收端优先兼容标准 Windows/macOS RustDesk 发送端（开启只看模式，接收端硬性拦截控制消息与非 `DEFAULT_CONN` 会话）。RustDesk 核心改动隔离在独立 fork/crate 并保存构建与源码清单；定制精简发送端推迟到 P0/P1 接收端验收后决策。
5. **鉴权与零令牌泄漏**：`ControlAccessMiddleware` 覆盖所有控制 HTTP/WS 入口；控制令牌绝不写入日志、绝不出现在 URL query 中。

---

## 2. 关键模块与契约设计

### 2.1 `ControlAuthority`（统一控制权与动作仲裁）
- **控制域（`ControlTarget`）**：`program`（TV2 选源）、`layout`（TV1 布局）、`presentation`（TV3 演示）、`ir`（旧红外迁移适配）。各 target 独立维护 `generation` 与锁定状态，互不干扰。
- **控制标识**：`boot_epoch + target + generation`，重启自动换新 `boot_epoch`，杜绝旧消息复活。
- **人工优先级与急停**：
  - 全局 `disarm()`：立即拒绝/丢弃所有未执行的自动提案，**不影响人工手动操作**；必须显式 `arm()` 才恢复自动执行。
  - 人工单次纠正（`manual_override`）：递增该 target `generation` 并可选施加短抑制窗口（`suppress_s`），使同代次及旧代次排队中的自动提案失效，到期后自动恢复。
  - 人工持续锁定（`manual_lock`）：递增 `generation` 并锁定该 target，所有自动提案拒绝，直到显式 `resume_auto`。
- **自动提案门槛**：校验 `armed`、目标未锁定、未在抑制窗内、提案 `boot_epoch` 匹配（若携带）、`generation` 不落后于当前 target 代次、未超 `ttl_ms`（以服务端单调时钟为准，不盲信调用方墙钟）、以及基于 `utterance_id + target + action_kind + desired_state` 的幂等去重窗口。
- **状态语义分离**：动作回执严格区分 `proposed → accepted → executing → completed | failed | unknown`，独立于实际观测态 `observed_state`。

### 2.2 `SpeakerTracker`（新鲜声纹身份状态机）
- 输入：`IdentityEvidence`（`audio_id`, `started_at`, `ended_at`, `candidate_user`, `top1_score`, `top2_score`, `margin`, `model_name`, `source`）。
- 严格准入：仅接受 `source == "voiceprint"`（新鲜声纹提取）；遇到 `text_rescue` / `session_smooth` / `legacy_cache` 等来源一律记录原因并拒绝用于身份切换决策。
- 状态流转：`unknown` ↔ `candidate` ↔ `confirmed`：
  - 单次达标（`top1_score >= accept_threshold` 且 `margin >= min_margin`）进入 `candidate` 或累积连续命中计数；
  - 达到连续命中次数或持续时长门槛后晋升 `confirmed`；
  - 切换已确认演讲者时启用滞回（更高门槛或连续证据）与最小保持时间（`hold_s`），防止短句抖动导致画面来回闪切；
  - 低置信度、未知者或证据过期后明确回落为 `unknown`，绝不强行归属上一位演讲者。

### 2.3 HTML 演示桥协议 v2（ACK + `deck_id` + 受控首帧认证）
- **跨源/独立演示页认证**：
  - 保留同源浏览器 cookie / `Authorization: Bearer` 认证。
  - 针对独立打开或跨源托管的 HTML 演示页（浏览器 `WebSocket` API 无法自定义 `Authorization` 请求头且受 `SameSite=Strict` 限制），为 `/ws/ppt_bridge` 增加**受控首帧认证模式**：允许通过显式配置的独立 bridge token（或运行时发放的短生命周期/专用桥令牌）在 WS 建立后的限定时间（如 3s）内发送首条 JSON 消息 `{"type": "auth", "token": "..."}` 完成认证；token 绝不放 URL、绝不打日志；超时或校验失败立即以 4401 关闭且不泄露任何业务状态。
- **命令确认闭环**：
  - 桥端连接 `hello` / `state` 携带 `deck_id` 与单调 `state_seq`。
  - 服务端下发 `goto` / `step` 携带唯一 `action_id` 与期望 `deck_id`，等待有限超时（默认如 1.5s）的 `{"type": "ack", "action_id": "...", "ok": true/false, "deck_id": "...", "page": ..., "step": ..., "state_seq": ...}`。
  - 超时未收到 ACK 返回 `status="unknown"`（绝不伪造成功、绝不推进已确认台词进度）；`deck_id` 不匹配显式报错。

---

## 3. 小颗粒度切片路线图（逐片实施、逐片验收）

每个切片遵循固定闭环：**明确范围与验收标准 → 交由 Codex 实现 → 独立逐行 diff 审计 + 自动化验证 → 通过后提交本地 checkpoint，再进入下一切片**。

| 切片 | 范围与核心交付 | 独立验收标准（可在本机完成） | 硬件/现场备注 |
|---|---|---|---|
| **Slice 1** | Python `app/control/authority.py`：`ControlAuthority`、`ActionProposal`、`ActionReceipt`、`ControlTarget` | `tests/unit/test_control_authority.py` 覆盖代次竞争、手动 override/lock/resume、全局 disarm/arm、TTL 过期、幂等去重、状态机与线程安全 | 纯离线逻辑可完整验收 |
| **Slice 2** | Python `app/control/speaker_tracker.py`：`IdentityEvidence`、`SpeakerTracker` 状态机 | `tests/unit/test_speaker_tracker.py` 覆盖多人交替、近分滞回、短句抖动、未知回落、显式拒绝 `text_rescue`/`session_smooth` | 阈值实测标定归 P3 现场录音集 |
| **Slice 3** | HTML 演示桥协议 v2：`deck_id`、`action_id` ACK、`state_seq` 与 `/ws/ppt_bridge` 首帧认证握手 | `tests/unit/test_html_bridge_v2.py` + 全部现有单测通过；覆盖未认证拒连/超时断连、首帧认证成功、ACK 成功/失败/超时 `unknown`、旧 `deck_id` 拦截 | 真浏览器跨源联调可后续补充 |
| **Slice 4** | 将 `ControlAuthority` 接入 `PresentationRouter` / `PresentationManager` / `ListenManager` / `routes.py` / 控制台（全局 disarm + presentation lock/resume + 手动递增代次） | 全量 `tests/unit` + `test_ppt_logic.py` + `scripts.h0_startup_smoke` 全通过；验证“手动翻页/锁定/急停后队列旧提案 0 落地”且保留关键词单时间线 | 不触发真实模型/串口/COM |
| **Slice 5** | P0 `rustdesk-p0` 逐来源/逐屏视频指标归属（`(peer_id, display)` 维度的 packets/decoded_batches/texture_uploads/consumers/frame_age） | `cargo test --lib --features flutter,hwcodec,vram,hongwai-p0 p0_` 验证多 peer/多 consumer 归属准确无串扰 | 真实无线 1→2→4 路画面实测需发送端与显示条件 |
| **Slice 6** | P1 原生导播核心 `director/` Rust crate（阶段 1）：`SourceRegistry` + `FrameDistributor`（单解扇出、慢消费丢旧帧、2s stale 判定） | `cargo test` 验证多消费者并发扇出、慢消费者不阻塞、掉线超时标 `stale` | 纯 Rust 核心，脱离 Flutter |
| **Slice 7** | `director/`（阶段 2）：`LayoutManager`（归一化自由布局、preview/apply、JSON 持久化）+ `OutputManager`（Windows `QueryDisplayConfig` 稳定绑定，热插拔拒静默换屏） | `cargo test` 覆盖布局校验/持久化/mock 热插拔保护 + 本机只读 DisplayConfig 烟测 | 三电视物理热插拔需接线实测 |
| **Slice 8** | `director/`（阶段 3）：独立 Win32 无边框原生输出窗口 + D3D11/WGPU 合成渲染原型，对接 `FrameDistributor` + `LayoutManager` | 编译通过 + 离屏合成像素断言 + 本机窗口渲染烟测（验证不依赖 Flutter 引擎） | 三电视扩展屏联调需物理接线 |
| **Slice 9** | `director/`（阶段 4）：Rust `ControlAuthority` + 本地受鉴权控制 API + 与 Python `Recognition` 进程对接契约（实现完整 2 进程解耦） | 跨进程集成回归：强制终止 Python 进程后手动切源/布局/HTML 翻页 100% 保持可用 | 最终 8 小时与彩排验收归 P4 |
