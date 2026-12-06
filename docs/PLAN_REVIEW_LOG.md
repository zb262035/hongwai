# 全链路规划对抗评审记录（PLAN_REVIEW_LOG）

评审模式：Antigravity（架构起草与修订） ↔ Codex（只读源码对抗挑刺，会话 `01a2411e-32da-7762-8796-5a3804531b15`）。

---

## Round 1（2026-12-04）— Codex 结论：`REJECT_NEEDS_REVISION`

Codex 对照真实源码提出了 14 项阻塞问题与 6 项非阻塞建议，已全部逐条采纳并在 `docs/MASTER_PLAN_V2.md`（v2）中彻底修订：

| # | Codex 阻塞挑刺 | v2 修订方案 |
|---|---|---|
| 1 | 缺少控制权切换方案，`stack` 模式会产生 Python/Rust 双控制面脑裂 | 新增不可变启动模式 `HONGWAI_MODE=standalone\|stack` 与完整归属表；`stack` 模式下 Python 禁用本地权威与本地演示执行器，手动/控制端点 fail-closed（503），Director 失联不静默回退 |
| 2 | 照搬 Slice 1 弱围栏：`disarm/arm` 不增代次、自动提案可缺省围栏、跨进程浮点时钟不可比、缺少识别角色限权 | 增设 **Slice A1** 协议规范与跨语言共享测试向量：`disarm()`/`arm()` 均递增全 target 代次；强制 `boot_epoch` + `expected_generation` + `capture_age_ms`；新增 `GET /api/actions/{id}` 与幂等重放；拆分 `operator`/`recognition`/`bridge` 三类角色凭据 |
| 3 | 全局 `disarm` 未覆盖自动 IR（`ListenManager._fire_ir_for_prompt` 直调串口） | `standalone` 模式纳入 Python `ControlTarget.IR`；`stack` 模式经 Director 申请短 TTL 仲裁授权并在发送前二次验期、回报终态，失联 fail-closed |
| 4 | 未证实“无 Flutter 接收”：`get_adapter_luid()` 与 `io_loop.rs:177` 存在 Flutter 全局耦合 | 提前设 **Slice A2 无头接收可行性闸门**，优先审计/解耦两处耦合，且诚实表述为“基于 Flutter-feature 构建的无头接收模式（不初始化 Dart 引擎与渲染插件）” |
| 5 | DLL 运行时/销毁生命周期未定义，且误称 DLL 带来故障隔离 | 明确单次初始化、原子取消与在途回调静止屏障、进程期保留 DLL 不 `FreeLibrary`、安全绝对路径加载；更正文档明确 DLL **不提供进程级崩溃隔离** |
| 6 | 帧 ABI 无法兼顾 CPU `ABGR` 与 VRAM 纹理指针，`FrameDistributor` 零拷贝口径过宽 | CPU 帧 C-ABI v1 强制验证的 CPU RAM 路径与显式 `ABGR/RGBA/BGRA` 枚举，回调期内拷贝给 Director；GPU 纹理直出单列 ABI v2（B4）；明确 `FrameDistributor` 零拷贝仅指入槽后多消费者扇出 |
| 7 | C 入口可能绕过 `core_main()` 导致 `Config::path()` 落回默认 `RustDesk` 目录 | 强制 `hongwai_rx_init(profile_dir_utf8)` 在任何懒配置前完成隔离路径设置并由一次性目录测试验证，失败即 fail-closed |
| 8 | Slice 9b 纯手写 HTTP/1.1 + RFC 6455 风险过大 | 保留 `director` 域核心纯 `std`，新增 `director-runtime` 选用离线已缓存的成熟 crate（`tokio 1.44.2`、`hyper 1.7.0`、`tokio-tungstenite`、`serde_json 1.0`），拆分为 **C1（传输安全）** 与 **C2（域 API）** |
| 9 | 鉴权策略自相矛盾且同源导入 HTML 演示页会继承控制台 Cookie | 明确三类角色边界与 `/ws/ppt_bridge` 跨源专用 `bridge_token` 例外（不回退 `operator_token`）；导入 HTML 演示页改由独立回环端口（`:35891`）只读托管，永不共享控制 Cookie |
| 10 | Slice 8b 混杂窗口/手写 D3D11 COM 虚表/性能工作，且缺线程与 Resize 契约 | 拆分为 **B1（CPU 合成）→ B2（单线程 Win32+GDI）→ B3（`windows 0.51.1` 生成绑定 D3D11 BGRA8）→ B4（GPU 合成/NV12 性能里程碑）**，明确单线程拥有权、Resize 释放引用与设备丢失处理 |
| 11 | `PPTManager` 目标选取不一致，COM Worker 生命周期含糊 | 选定持久化单线程 STA COM Worker，拆分为 **D2（重构 `PPTManager` 统一文稿与窗口绑定）** 与 **D3（STA Worker + RPC + 超时 `unknown` 不盲重试）** |
| 12 | Recognition 缺观测快照与终态回执同步协议，易在 `accepted` 时误推进时间线 | 增设 **Slice D4**：定义观测快照与终态回执契约，仅 `completed` 提交 `commit_hit`，保留 `unknown` |
| 13 | `ListenManager` 缺入队前采集时间戳、`SpeakerTracker` 缺老化/去重、`switched` 恢复边界未明 | 拆分为 **E2（升级 `SpeakerTracker` 老化/乱序/去重/候选过期 + 入队前采时间戳且在救回平滑前出证据）** 与 **E3（绑定、`off/shadow/live`、解锁后需新鲜证据不重放、区分合成管道测试与真语料闸门）** |
| 14 | 直接对 `C:/hongwai` WAL 库用 `mode=ro` 在缺失 `-shm` 时可能失败或触发写操作 | 改为**快照优先（`--source-dir`）**为主路径；直接 `--legacy-dir` 严格检验无写与现有 WAL 可读性，否则安全中止，绝不建 sidecar、绝不对活跃库用 `immutable=1` |

此外全部 6 项非阻塞改进（进程措辞修正、TV3 HTML 窗口独立性限定、可量化重启验收指标、持久化与预览反压边界、DLL 搜索路径与 DPAPI 文件 ACL）均已并入 v2。

---

## Round 2（2026-12-04）— Codex 结论：`REJECT_NEEDS_REVISION`（11/14 通过，剩余 3 项精准收口）

| # | Codex 剩余阻塞点 | v3 最终修订 |
|---|---|---|
| 1 | 自动 IR 授权存在 `disarm` 撤销竞态 | 明确以 `mark_executing` 为不可逆物理提交点（`disarm` 仅阻断未进入执行态的提案，绝不虚构撤销已发串口）；限定 `recognition` 仅可对自己提交且 `EXECUTING` 的动作上报终态，超时转 `UNKNOWN`；纳入 A1 测试向量 |
| 2 | 仅靠 `capture_age_ms` 无法防挂起/传输滞后；缺少识别会话轮换与重启撤防执行方 | 引入 `supervisor` 最小权限角色（重启识别时先调 `disarm` 并轮换 `recognition_session_id`）及服务端签发短时效 `fence_id`（`GET /api/control/fence`），Director 用自身单调时钟同时检验 `fence_expires_at` 与 `capture_age_ms` |
| 3 | 同主机不同端口（RFC 6265 §8.5）共享 Cookie，原“零 Cookie”口径失实 | 更正为双层边界：Host-only Cookie 配合不同主机（`127.0.0.1:35890` vs `localhost:35891`）提供真 Cookie 隔离；静态托管端严格忽略且不反射 Cookie、零控制接口，`:35890` 对演示 Origin 一律 403；同步修正 D1 验收标准 |
| 附加 | 离线 Cargo 锁定验证、`A4` mock 边界、`B4` 移出强制串行链 | 在 §3.5 与 Slice B2 明确 `Cargo.lock` 锁定与 Rust 1.75 `cargo check --locked --offline` 前置闸门（注明 `tokio-tungstenite` 来自 `cargo/git/checkouts` 缓存）；标明 A4 为 mock 契约验证、B4 为独立可选性能里程碑 |

---

## Round 3（2026-12-04）— Codex 结论：`APPROVE`（双方达成一致，冻结规划进入实施）

- 全部 3 项 Round-2 剩余阻塞点复核通过（IR 不可逆提交点与回执上报边界、Supervisor 撤防/识别会话轮换与服务端短时效 `fence_id`、RFC 6265 §8.5 Host/Origin/Cookie 准确边界与 D1 测试口径）。
- 离线 Cargo `--locked --offline` 前置闸门、A4 mock 边界、B4 移出强制串行链均确认清晰。
- 双方正式签署批准 `docs/MASTER_PLAN_V2.md`，按 Slice A1 → F3 依赖顺序逐片施工并逐片验收。
