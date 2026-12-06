# 无线演示导播与语音控制系统 — 全链路完整实施规划（MASTER_PLAN_V2）

状态：**双方签署批准（Antigravity + Codex Round 3 `APPROVE`，会话 `01a2411e-32da-7762-8796-5a3804531b15`）** · 日期：2026-12-04  
开发边界：`C:/hongwai-next` 与 `C:/hongwai-next/rustdesk-p0`（严格保护 `C:/hongwai` 与 `C:/hongwai-next-rustdesk` 只读，禁止写入/重启/装包/调设备）。

---

## 1. 产品目标、硬红线与诚实验收边界

### 1.1 系统目标
本机（Windows 11, i7-14700, RTX 4060, 32GB RAM）作为**导播接收与控制主机**：
- 接收多台 Windows/macOS 发送电脑通过无线局域网送出的屏幕画面（首轮 4 路 1080p30，数量配置化）；
- 输出到 3 台物理电视 + 1 台操作屏：
  - **TV1**：多来源自由布局合成（网格、一大多小、归一化自由矩形、z-order、同源复用、预览与原子应用）；
  - **TV2**：独立选源全屏输出（已在线源切换不重连、不影响 TV1）；
  - **TV3**：本机 PowerPoint 或 HTML 演示文稿控制（手动 + 语音跟页）；
  - **操作屏**：Web 导播控制台。**输出独立性边界**：TV1/TV2 由原生独立输出窗口承载，操作屏浏览器最小化、刷新或关闭均不影响 TV1/TV2；TV3 原生 PPT 独立于操作屏浏览器，而 TV3 HTML 演示依赖其独立的演示展示浏览器窗口（关闭演示展示窗本身会终止 HTML 画面，但关闭操作屏控制台窗不影响它）。
- 语音控制双轨解耦：
  - **台词跟页**：保留跨角色合并的**关键词单时间线**（`PresentationManager`）；
  - **演讲者切源**：仅由独立 `SpeakerTracker` 的新鲜声纹证据驱动（`off` / `shadow` / `live`）。

### 1.2 工程硬红线
1. **单向接收、非远控**：绝不向发送端注入键鼠、剪贴板、文件传输、终端、RDP、端口转发、摄像头或回传音频；接收端强制 `DEFAULT_CONN` 与只看选项。
2. **两类显示标识严格分离**：远端发送屏幕索引固定命名为 `remote_display`；本机物理输出严格按 Windows DisplayConfig `device_path` 绑定，热插拔缺失或歧义进入 `PendingRebind`，绝不按 `\\.\DISPLAYx` 或 EDID 静默换屏。
3. **单一权威演示路由**：任何时刻仅存在一个权威 `PresentationRouter`（独立模式在 Python；双服务栈模式唯一归属 Director），显式选择 `native` 或 `html`，未选拒绝动作，HTML 掉线冻结，禁止静默跨后端回退。
4. **严格控制权与人工优先**：启动默认 `disarmed`；全局 `disarm()` 与 `arm()` 均递增全部 target 代次以作废历史在途自动提案；自动 IR 同样纳入 `ControlTarget.IR` 仲裁；按 `target`（`program` / `layout` / `presentation` / `ir`）独立 `generation`、单次覆盖与持续锁定。
5. **角色分离鉴权与零令牌泄漏**：控制令牌仅存在于运行期内存与受控环境变量，绝不写日志、绝不放 URL query；操作员（`operator`）、监督器管理（`supervisor`）、识别服务（`recognition`）、HTML 演示桥（`bridge`）角色权限严格隔离；导入 HTML 演示页采用独立 Origin（且推荐独立 Host 如 `localhost:35891` 配 Host-only Cookie 实现真 Cookie 隔离；静态服务忽略且不反射 Cookie，控制 API 拒绝演示 Origin 变更请求）。
6. **诚实验收边界**：本机离线/编译/集成测试验证软件逻辑、协议契约、本地窗口与只读系统枚举；物理多电视接线、真实无线多发送端画质/延迟、真实麦克风 500 片段语料标定、真实串口/PowerPoint 与 8 小时彩排归入现场硬件验收闸门，绝不以离线/合成测试冒充现场硬件通过。

---

## 2. 已有代码基线（本地已完成切片，历史记录见 `docs/CONSTRUCTION.md`）

仓库当前已落盘并经过单元验证的基础代码包括：
- H0/P0 缺陷收口（主仓 `883d8f0`、`rustdesk-p0` `ee9bdf4`）
- Python 侧 `app/control/authority.py`（Slice 1，`bf48ffa`）、`app/control/speaker_tracker.py`（Slice 2，`9a84457`）、HTML 演示桥 v2（Slice 3，`e316315`）、演示控制接入（Slice 4，`c22c23c`）
- `rustdesk-p0` 逐 `(peer_id, remote_display)` 视频指标与消费者追踪（Slice 5，`3f17f30`）
- `director/` 域核心：`source_registry.rs`、`frame_distributor.rs`（Slice 6，`d90c9a1`）、`layout_manager.rs`（Slice 7a，`21726c0`）、`output_manager.rs`（Slice 7b，`46b19eb`）

---

## 3. 目标系统架构（双核心服务 + 受监督辅助器）

系统由 **2 个核心常驻服务（`Director` + `Recognition`）+ 2 个受监督轻量辅助进程（`Supervisor` + `PPT COM STA Worker`）** 组成：

### 3.1 启动模式与唯一控制权归属（消除脑裂）

通过不可变启动环境变量 `HONGWAI_MODE` 严格区分两种运行模式（启动后禁止运行时切换）：

| 能力域 | `HONGWAI_MODE=standalone`（Python 独立开发/H0 兼容模式） | `HONGWAI_MODE=stack`（生产双服务栈模式） |
|---|---|---|
| 控制权权威（`boot_epoch` / `generation` / `disarm` / `lock`） | Python 本地 `ControlAuthority` | **仅 Director 唯一拥有** |
| 演示后端与文稿选择（`PresentationRouter`） | Python 本地 `PresentationRouter` | **仅 Director 唯一拥有**（Python 不实例化可用本地执行器） |
| HTML 演示桥（`/ws/ppt_bridge`、ACK、观测态） | Python `HtmlPptManager` | **仅 Director 唯一拥有** |
| 原生 PowerPoint 执行 | Python 本地 `PPTManager` | **仅 Director 托管的持久化 STA COM Worker** |
| 关键词单时间线（`PresentationManager`） | Python 本地轮询本地路由 | Python 运行，**消费 Director 观测快照与终态回执** |
| Python 手动翻页与控制 API（`/api/ppt/*`、`/api/control/*`） | 本地执行 | **明确 fail-closed 拒绝（HTTP 503，指引转交 Director）**，绝不本地执行 |
| 自动 IR（`ControlTarget.IR`） | 经 Python `ControlAuthority(IR)` 仲裁后执行 | 每次发送前向 Director 提交 `target=ir` 自动提案；**以 Director `mark_executing` 授权返回作为不可逆执行提交点**（不承诺 `disarm` 能撤销已进入物理串口发射窗口的动作，UI/日志明示）。Recognition 仅可在返回的短发送窗（`max_send_ms`）内触发 `SerialManager.send_hex` 并向 `POST /api/actions/{action_id}/result` 回报 `completed\|failed\|unknown`（超时未回报由 Director 转 `unknown`）；Director 失联或未授权即 fail-closed 拒绝（不用本地缓存布尔值） |
| Director 失联时 | 不适用 | Recognition 全部自动动作 fail-closed，绝不静默回退本地执行 |

### 3.2 跨进程控制权与围栏协议（Slice A1 先行固化）
在将 `ControlAuthority` 移植到 Rust 之前，先制定共享协议规范与**跨语言一致测试向量**（`docs/contracts/control_authority_vectors.json`，Python 与 Rust 单测共同执行）：
1. **强制代次刷新**：`disarm()` 与 `arm()` **均递增全部 4 个 target 的 `generation`**，确保任何在 `disarm` 前入队的自动提案在 `arm` 后也绝对无法复活执行。
2. **识别会话与服务端签发短时效围栏（防传输滞后与旧识别进程复活）**：
   - Director 维护当前活跃的 `recognition_session_id`。每当 `Recognition` 启动或被 Supervisor 重启替换时，由 Supervisor（持独立管理权限）先调用 `POST /api/control/disarm` 与 `POST /api/control/recognition_session/rotate`，立即作废旧 `recognition_session_id` 并确保系统处于 `disarmed`。
   - Recognition 通过 `GET /api/control/fence` 定期/起句向 Director 领取**服务端单调时钟绑定的短时效围栏** `{boot_epoch, recognition_session_id, fence_id, target_generations, ttl_ms}`（由 Director 自身单调时钟签发并记录 `fence_expires_at`）。
   - 严格/栈模式下，每条 `AUTO` 提案**必须**携带 `boot_epoch`、`recognition_session_id`、`fence_id`、`expected_generation` 及非负 `capture_age_ms`。Director 在 `submit()` 与 `mark_executing()` 两处**同时校验**：(a) `server_now <= fence.expires_at`（用服务端自身单调时钟封顶传输/挂起延迟，挂起客户端无法伪造新鲜度）、(b) `capture_age_ms <= ttl_ms`、(c) `recognition_session_id == current` 且 `expected_generation == current`。
3. **不可逆提交点与 IR 外部执行回执**：对物理不可撤销副作用（如已进入执行态的串口 IR / 已发出的 COM 命令），明确 `mark_executing` 为不可逆提交点；`disarm` 保证阻断所有未进入执行态的提案，但不虚构撤销已发物理动作。`recognition` 角色仅允许对其本人提交且处于 `EXECUTING` 态的 `action_id` 调用 `POST /api/actions/{action_id}/result` 上报终态（超期未报自动标 `UNKNOWN`）。
4. **幂等重放与结果查询**：保留 `request_id` 与 `action_id` 索引；提供 `GET /api/actions/{action_id}` 与基于 `request_id` 的幂等回执查询（传输超时后调用方先查结果，绝不盲目重发 `next`/`prev`）。
5. **观测快照与回执协议**：Director 提供 `GET /api/observations/presentation`（含 `backend`, `deck_id`, `obs_seq`, `connection_epoch`, `page`, `step`, `connected`）；`POST /api/proposals` 关联终态 `ActionReceipt`（`completed | failed | unknown` + `observed_state`）。Recognition 仅在确认 `completed` 时提交 `PresentationManager.commit_hit()`，`unknown` 保持未确认。

### 3.3 四类角色鉴权与演示页 Origin/Cookie 隔离边界
消除原有鉴权策略的模糊点，明确四条独立边界：

| 凭据角色 | 传递方式 | 允许访问范围 | 明确禁止 |
|---|---|---|---|
| **Operator（操作员）** | 同源登录换取 Host-only（不设 `Domain` 属性）`HttpOnly; SameSite=Strict` Cookie，或本机 `Authorization: Bearer <operator_token>`（均校验 Origin 白名单） | Director 全部手动控制、来源/布局/显示绑定、`arm`/`disarm`/`lock`/`resume`、预览图、`/director.html` | 令牌绝不入 URL / 日志 |
| **Supervisor（监督器）** | 仅回环 `Authorization: Bearer <supervisor_token>`（无 Origin） | `POST /api/control/disarm`、`POST /api/control/recognition_session/rotate`、`GET /health`、`GET /ready` | 严禁 `arm`、手动切源、翻页或修改业务配置（最小权限） |
| **Recognition（识别服务）** | 仅回环 `Authorization: Bearer <recognition_token>`（无 Origin） | `GET /api/control/fence`、`POST /api/proposals`（强制 `source=auto`）、`POST /api/actions/{id}/result`（限本人 `EXECUTING` 动作）、`GET /api/observations/*`、`GET /api/actions/*`、`GET /health` | 严禁提交 `source=manual`、调用 `arm`/`disarm`/`lock`/`resume`、轮换会话或修改来源/布局/绑定（一律 403） |
| **Bridge（HTML 演示桥）** | 独立专用 `bridge_token`（栈模式下**绝不回退为 `operator_token`**），通过 `/ws/ppt_bridge` 建立连接后限时首帧 JSON `{"type":"auth","token":"..."}` 认证 | 仅 `/ws/ppt_bridge` 接收演示指令并回报 `hello`/`status`/`ack` | 严禁访问任何 `/api/*` HTTP 控制端点 |

- **跨源例外明示**：仅 `/ws/ppt_bridge` 显式允许非操作台 Origin 通过专用 `bridge_token` 首帧认证；其余全部 HTTP/WS 入口保持严格 Origin 白名单。
- **HTML 演示页独立托管 Origin 与 RFC 6265 Cookie 边界（诚实建模）**：
  - 按 RFC 6265 §8.5，同一主机不同端口（如 `127.0.0.1:35890` 与 `127.0.0.1:35891`）提供 **Origin 隔离**但不提供浏览器 Cookie 隔离。
  - 因此采用双层隔离：(a) 控制台使用 Host-only Cookie（不设 `Domain`），推荐操作台走 `http://127.0.0.1:35890`、独立只读演示托管走 `http://localhost:35891`（不同主机实现真正的浏览器 Cookie 隔离）；(b) 即便通过同主机不同端口访问 `:35891`，演示静态托管服务也严格**忽略且绝不反射/记录 `Cookie` 请求头**、**不暴露任何 `/api/*` 控制接口**，同时 `:35890` 控制 API 在鉴权前置校验中对来自 `:35891` 的任何 `Origin` 一律返回 **403 拒绝变更**。演示页仅持窄权限 `bridge_token` 首帧认证连回 `/ws/ppt_bridge`。

### 3.4 RustDesk 无头接收边界（可行性先行 + 诚实口径）
- **定位修正**：当前 `rustdesk-p0` 构建复用已验证的 `--features flutter,hwcodec,vram,hongwai-p0` 生成 `librustdesk.dll`；准确表述为**“基于 Flutter-feature 构建的无头接收模式（不初始化 Dart 引擎与 Flutter 渲染插件）”**，在证明可完全剥离前不宣称“编译期零 Flutter 模块”。
- **先行可行性闸门（Slice A2）**：在投入 HTTP/WS 服务器和 GPU 渲染前，先用最小探针验证：
  1. 审计并解耦无头路径触及的 Flutter 全局耦合（重点：`client.rs:2658` `VideoHandler::get_adapter_luid()` -> `flutter::get_adapter_luid()`，以及 `client/io_loop.rs:177` 剪贴板会话注册表访问）；
  2. 新增最小隔离初始化函数 `hongwai_rx_init(profile_dir_utf8)`：在任何 `Config` 懒加载之前设定独立应用名 `HongwaiDirector` 与隔离配置/日志目录（绝不依赖 `APPDATA` 覆盖 KnownFolders，且用一次性隔离目录测试验证，无法建立隔离则 fail-closed）；
  3. **CPU 帧 C-ABI v1（显式像素格式与生命周期）**：
     - 强制经过验证的 CPU RAM 解码输出路径（`pixelbuffer=true` / 禁用 VRAM 透传），按真实 `scrap::ImageFormat`（明确区分 `ABGR` / `RGBA` / `BGRA`，绝不把 `ABGR` 误标为 `BGRA`）填充定长 `#[repr(C)] HongwaiVideoFrameV1 { struct_size, abi_version, session_id, session_epoch, remote_display, width, height, stride, pixel_format, data_ptr, data_len }`；
     - `data_ptr` 仅在回调期间有效，Director 回调内同步拷贝至自有 `Vec<u8>` 后送入 `FrameDistributor`（明确：`FrameDistributor` 的零拷贝仅针对**入槽后的多消费者扇出**，并非从解码到显示的端到端零拷贝）；
     - 明确 C-ABI 生命周期：单次初始化、不透明会话句柄、原子 `cancelled` 标志 + 在途回调计数屏障（`destroy` 阻塞等待在途回调归零，确保销毁后 0 回调）、重连递增 `session_epoch` 忽略旧回调；**进程存活期内保留 `librustdesk.dll` 不执行 `FreeLibrary`**，规避上游 detach 重连线程悬垂代码卸载风险；加载 DLL 强制绝对路径 + `LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS`。
  4. **故障隔离诚实口径**：加载 DLL **不提供进程级崩溃隔离**（解码器发生访问违例或 abort 会终止 Director）。如现场压测出现解码器崩溃风险，再在后续独立演进为单独解码子进程；本版不把 DLL 包装成崩溃隔离。
  5. **AGPL-3.0 诚实口径**：动态调用 `librustdesk.dll` 不规避 AGPL-3.0 义务，仅用于构建解耦与快速迭代；发布包统一归档 `rustdesk-p0` 与 `director` 源码、补丁与依赖许可。

### 3.5 Rust 分层结构与离线成熟依赖（放弃纯手写网络栈与手写 COM 虚表）
隔离缓存 `C:/hongwai-next-tools/cargo` 已盘点到相关离线源码（其中 `tokio 1.44.2`、`hyper 1.7.0`、`hyper-util 0.1.17`、`http 1.3.1`、`http-body-util 0.1.3`、`serde 1.0.228`、`serde_json 1.0.118`、`windows 0.51.1`、`winapi 0.3.9` 位于 `registry/src`；`tokio-tungstenite` 与 `tungstenite-rs` 位于 `C:/hongwai-next-tools/cargo/git/checkouts`，对应 `rustdesk-p0/Cargo.lock` 固定 git rev）。**前置构建闸门**：包目录存在不等于传递依赖图已证明在 Rust 1.75.0 下离线可编；**Slice B2 建立 `director-runtime` 时必须首步锁定并提交 `Cargo.lock`，实际执行 `cargo check --locked --offline` 通过后才视为依赖闸门放行**。
- **`director/`（`hongwai-director` 域核心库）**：保持极简纯 `std`（0 外部依赖，0.01s 单测），承载 `source_registry`、`frame_distributor`、`layout_manager`、`output_manager`、`control_authority`、`compositor`。
- **`director-runtime/`（运行期与传输/窗口/安全层）**：使用上述已锁定离线 crate（WS 固定使用与 `rustdesk-p0/Cargo.lock` 一致的 `tokio-tungstenite` 缓存 git rev；强制请求头/体/WS 消息大小上限、超时、并发上限、独立 WS 读写任务，等待 ACK 绝不阻塞读循环或无关 HTTP 请求），以及 `windows 0.51.1` / `winapi 0.3.9` 生成绑定（**零手写 COM 虚表**）实现 DPAPI 凭据库（含文件 ACL + 原子替换 + 当前用户凭据恢复说明）、Win32 `WS_POPUP` 输出窗口、GDI DIB Presenter 与 D3D11 BGRA8 SwapChain Presenter。
- **渲染线程与格式边界**：
  - 每个输出窗口由单一专属线程串行拥有 Win32 消息泵、D3D11 ImmediateContext 与 DXGI `Present`/`ResizeBuffers`（遵循微软 D3D11/DXGI 线程与 Resize 前释放全部后备缓冲引用规范），显式处理 DPI、热插拔/`PendingRebind` 占位、遮挡、设备丢失（`DXGI_ERROR_DEVICE_REMOVED/RESET`）与干净关闭。
  - 首版呈现路径为 **BGRA8 上传呈现**（明确：CPU 合成 + GPU 上传仍含 CPU 合成开销）；GPU 侧着色器合成与 NV12 平面纹理直出归入独立性能里程碑 **B4**，避免在未实测前把性能工作与窗口生命周期耦合。

### 3.6 TV3 原生 PowerPoint 隔离执行器与安全契约
- **固定生命周期**：采用**持久化单线程 STA COM Worker 子进程**（`scripts/ppt_com_worker.py`），由 Director 启动并托管，通过有界行分隔 JSON-RPC 通信（带消息泵、单请求截止时间、超期返回 `unknown` 且绝不对 `next`/`prev` 相对命令盲目重试、卡死可安全重启）。
- **文稿身份统一解析**：彻底重构 `PPTManager` 内部不一致的目标选取逻辑——要求所有动作（`status` / `next` / `prev` / `goto` / `animation` / `placement`）统一按已绑定的 `deck_id`（规范 `FullName` / `Name`，未保存或同名歧义文稿除非显式绑定一律拒绝）解析对应的 `Presentation` 与其专属 `SlideShowWindow` HWND；窗口定位明确换算物理像素、Office points 与显示器 DPI。

### 3.7 新鲜独立声纹证据与 P3 切源策略
- 升级 `SpeakerTracker`：增加最大证据年龄校验（基于采集时间戳 `ended_at` 而非入队时间）、乱序时间戳拒绝、有界 `audio_id`/`evidence_id` 去重（防止重放单条证据累积命中次数）以及候选中断超时过期（`candidate_gap_s`）。
- 升级 `ListenManager`：音频入队前即记录 `audio_id` 与单调采集起止时间戳；在 `_rescue_speaker` 和 `_session_smooth_speaker` **之前**、且独立于 ASR 文本是否有效，直接产出原始新鲜 `IdentityEvidence(source=VOICEPRINT)` 送入 `SpeakerTracker`。
- **解锁/复臂策略**：`disarm` 或 `lock` 期间被拒绝的切源提案**永不重放**；恢复后需等待新的新鲜声纹证据确认或人工操作。
- 数据库新增 `speaker_video_bindings` 表及 `auto_video_mode`（`off | shadow | live`，默认 `off`）。合成 500 样本测试仅验证评测工具管道，真实语料准确率仍须独立现场语料闸门验收。

### 3.8 持久化边界、运维监督与只读安全迁移
- **重启持久化矩阵**：
  - 持久化：`SourceConfig`（仅 `credential_ref`）、DPAPI 加密凭据文件、`LayoutSpec`（active）、`OutputBindingRecord`、`speaker_video_bindings`、`auto_video_mode`；
  - 运行期重置（重启清空）：`boot_epoch`、`generation`、`armed=false`（默认撤防）、锁状态、动作回执、帧缓存与有界预览缓存（慢预览客户端不得反压输出线程）。
- **受监督双服务栈（`scripts/run_director_stack.py`）**：区分存活探针（liveness）与就绪探针（readiness）；隔离传递三类随机令牌；强制终止 `Recognition` 后验证可量化故障指标（Director 控制响应延迟、输出帧连续性、锁/回执保留、识别重连后观测同步与保持 `disarmed`），日志按体积轮转并脱敏。
- **保护旧目录的 WAL 安全迁移（`scripts/migrate_from_legacy.py`）**：
  - 严禁导入 `app.storage` 读取 `C:/hongwai`；
  - **推荐默认路径（快照优先 `--source-dir`）**：对外部已取得的一致性快照目录执行 SQLite `backup()` + `PRAGMA integrity_check` + 用户↔声纹一致性校验 + SHA-256 清单，写 `C:/hongwai-next/data/` 前先生成可回滚快照；
  - 可选直接读取 `--legacy-dir` 模式：严格验证只读无写且现有 WAL/SHM 状态可直接只读打开；若 SQLite 提示需建 `-shm`/checkpoint 或文件不完整则**直接安全中止并给出离线拷贝步骤**，绝不创建 sidecar、绝不改日志模式、绝不对可能活跃库使用 `immutable=1`、绝不停启旧服务。

---

## 4. 最终依赖顺序与小颗粒度切片任务表（Slice A1 – F3）

严格按依赖顺序逐片执行、逐行审阅、独立自动化验收、逐片提交：

| 切片 | 归属 | 范围与核心交付 | 独立退出闸门（本机可验证） |
|---|---|---|---|
| **A1** | `docs/contracts/` | 固化控制权与双服务协议规范 + 跨语言共享测试向量 `control_authority_vectors.json`（含 `disarm/arm` 递增代次、服务端签发 `recognition_session_id` + 短时效 `fence_id`、必填围栏、`capture_age_ms` + 传输滞后拒绝、IR 不可逆提交点与回执上报边界、四类角色权限、`GET /api/actions/{id}`、观测快照契约） | JSON Schema / 向量完整性校验 + 与规划红线逐条核对 |
| **A2** | `rustdesk-p0/` | **无头接收可行性闸门**：审计并解耦 `get_adapter_luid` / 剪贴板会话耦合；实现最小 `hongwai_rx_init` 隔离配置路径（验证不写 `RustDesk` 默认目录）；实现 CPU RAM 路径 `DirectorUiSession` 与版本化 `HongwaiVideoFrameV1`（显式 `ABGR/RGBA/BGRA`）及回调静止屏障；不初始化 Dart 引擎。**若失败立即停止下游接收工作** | `cargo test --lib --features flutter,hwcodec,vram,hongwai-p0` 覆盖隔离配置、格式映射、非 `DEFAULT_CONN` 拦截与销毁后 0 回调 |
| **A3** | `director/` + `app/control/` | 升级 Python `ControlAuthority` 并实现 Rust `director/src/control_authority.rs`，双方共同跑通 `control_authority_vectors.json` 全部向量（含 `disarm/arm` 作废旧提案、服务端 `fence_id` 过期与滞后拦截、识别会话轮换拒旧实例、IR 不可逆提交点与回执上报权限）；并在 Python 独立模式下把 `_fire_ir_for_prompt` 纳入 `ControlTarget.IR` | Python + Rust 双端 100% 通过同一份向量集 + IR 急停阻断单测通过 |
| **A4** | `app/` | Python 启动模式切换（`HONGWAI_MODE=standalone\|stack`）：实现 `RemoteDirectorAdapter`（本切片先以 mock 远端契约验证，真实双进程联调归 D4/F1）；`stack` 模式下禁用本地演示执行器与本地权威，手动/控制端点 fail-closed，自动 IR 走 Director 提交与回执上报；保持 `standalone` 模式全量回归 | 单元/路由测试覆盖 `stack` 模式零本地执行、Director 失联 fail-closed、`standalone` 零回归 |
| **B1** | `director/` | `compositor.rs`：纯 Rust 离屏合成器（显式支持 `Bgra8` / `Rgba8` / `Abgr8` 转换、`Contain`/`Cover`/`Stretch`、`z_order`、同源复用、`Waiting`/`Stale` 显式占位图、无依赖 BMP 预览编码） | `cargo test` 像素级精确断言 + 0 warnings |
| **B2** | `director-runtime/` | 建立 `director-runtime` crate，**首步锁定并提交 `Cargo.lock` 通过 Rust 1.75 `cargo check --locked --offline` 依赖闸门** + `credential_vault.rs`（DPAPI + 原子写入 + ACL）+ `output_window.rs`（单线程 Win32 `WS_POPUP` 窗口、物理坐标、DPI、GDI DIB 呈现、`PendingRebind` 占位与干净关闭） | `cargo check --locked --offline` + `cargo test --locked --offline` 覆盖 DPAPI 本机加解密与 Win32 窗口生命周期烟测 |
| **B3** | `director-runtime/` | D3D11 BGRA8 SwapChain Presenter（基于生成 `windows` 绑定、单线程 ImmediateContext + DXGI、`ResizeBuffers` 缓冲释放、设备丢失处理与后端诊断上报，支持无 GPU 回退 GDI 并显式标示） | `cargo test --locked --offline` 覆盖创建/呈现/尺寸变化/清理及后端诊断字段验证 |
| **C1** | `director-runtime/` | 成熟 HTTP/1.1 + RFC 6455 WS 传输与安全层（`hyper` + 锁定离线 `tokio-tungstenite`）：有界头/体/消息、超时、并发上限、四类角色鉴权中间件（`operator`/`supervisor`/`recognition`/`bridge`）、Origin 白名单、`/ws/ppt_bridge` 独立读写任务与协议负向测试 | 全套安全/协议负向集成测试（超长头/体、畸形帧、越权角色 403、外源 Cookie 拒绝、并发不阻塞） |
| **C2** | `director-runtime/` | 领域控制 API + `SessionPool`（`ReceiverBackend` trait + `MockReceiverBackend`）：来源/布局/输出/绑定/仲裁/围栏签发/提案/回执查询/有界非阻塞预览 BMP 端点与重启状态持久化 | 端到端 HTTP 集成测试覆盖全量 CRUD、4 路模拟推帧、TV2 热切源、慢预览不阻塞主输出 |
| **C3** | `rustdesk-p0/` + `director-runtime/` | 导出完整版本化 `hongwai_rx_*` C-ABI 动态库接口与 `RustDeskDllBackend`（绝对路径安全加载、进程期保留 DLL、ABI 版本校验、无真发送端不造假画面） | `rustdesk-p0` 单元测试 + `director-runtime` DLL 符号/ABI 探针与生命周期测试 |
| **C4** | `director-runtime/` | `SessionPool` 完整接入 `RustDeskDllBackend`：重连 `session_epoch` 拒旧帧、`remote_display` 校验、断开/过期资源回收与统计 | 模拟重连风暴/旧 epoch 帧拦截/资源计数回归测试 |
| **D1** | `director-runtime/` | Director 侧 HTML 演示闭环：独立回环只读静态托管（`:35891`，防穿越、忽略且不反射 Cookie、无控制接口；`:35890` 对演示 Origin 一律 403）+ Director 权威 `PresentationRouter` + `/ws/ppt_bridge`（专用 `bridge_token`、`deck_id`、`action_id` ACK、超时 `unknown`） | 集成测试验证演示服务忽略/不反射 Cookie、`:35890` 拒演示 Origin 403、专用 `bridge_token` 首帧认证与 ACK 并发不阻塞 |
| **D2** | `app/managers/ppt_manager.py` | 重构 `PPTManager` 统一文稿与放映窗身份绑定（全操作一致按绑定 `FullName/Name` 解析目标，拒绝未保存/歧义文档，物理像素/DPI 定位换算） | 离线 mock COM 单元回归覆盖全部动作与错配拒绝 |
| **D3** | `scripts/ppt_com_worker.py` + `director-runtime/` | 持久化 STA COM Worker 子进程 + Director RPC 客户端（有界帧、消息泵、超时 `unknown` 不盲目重试 `next`/`prev`、异常重启与回执入库） | 模拟 COM 后端集成测试覆盖超时 `unknown`、顺序执行、异常重启恢复 |
| **D4** | `app/` + `director-runtime/` | `stack` 模式下 `PresentationManager` 与 `ListenManager` 消费 Director 观测快照与终态回执：仅 `completed` 推进时间线、人工跳页重锚、Recognition 重启后重同步 | 双服务闭环集成测试覆盖延迟 ACK、人工跳页抢占与识别重启恢复 |
| **E1** | `director-runtime/` + `templates/` + `static/` | 导播 Web 控制台 `/director.html` + `director-console.js`（由 Director 托管、`portal.html` 联动）：急停/锁、来源、TV1 布局预览/应用、TV2 切源、显示绑定向导（`PendingRebind` 告警）、TV3 控制、低帧率预览 | JS 语法检查 + 鉴权加载 + 全 API 契约自动化校验 |
| **E2** | `app/control/speaker_tracker.py` + `app/managers/listen_manager.py` | 升级 `SpeakerTracker`（最大采集年龄、乱序拒绝、`audio_id` 去重、候选中断过期）+ `ListenManager` 入队前采集时间戳并在救回/平滑前直出新鲜声纹证据 | 单元测试覆盖重放拦截、老化拒绝、ASR 空文本独立声纹事件与零非声纹污染 |
| **E3** | `app/storage.py` + `app/api/routes.py` + `scripts/eval_speaker_video.py` | `speaker_video_bindings` 表与 CRUD、`off/shadow/live` 策略（解锁后需新鲜证据不重放旧切源）、Shadow JSONL 日志、离线评测工具（合成 500 样本验证管道 + 保留真语料闸门） | 全量 Python 单测 + Shadow 审计测试 + 500 合成样本跑通评测报告 |
| **F1** | `scripts/run_director_stack.py` + `tests/` | 双服务监督器（区分 liveness/readiness、三令牌隔离传递、脱敏日志轮转、识别崩溃自动重启）；真实双进程故障注入测试（强杀 Recognition 测量 Director 延迟/帧连续性/锁与回执保持/重启保持 `disarmed`） | 真实双进程故障注入集成测试全绿 |
| **F2** | `scripts/migrate_from_legacy.py` + `tests/` | 快照优先一致性迁移与回滚工具（`--source-dir` 默认 + `--legacy-dir` 严格只读/WAL 条件校验失败即中止 + 用户/声纹一致性 + SHA-256 + 目标回滚包） | 离线临时 WAL 库全量正/负向与回滚单测全绿 |
| **F3** | `scripts/` + `docs/p4/` | 发布与现场验收包：`generate_compliance_manifest.py`（AGPL-3.0 源码/补丁/许可清单）+ `HARDWARE_ACCEPTANCE_RUNBOOK.md`（P0 1→2→4 无线、三电视热插拔、TV3、500 真语料、8 小时彩排）+ 全仓库终验回归 | 全仓库 Rust + Python + 双进程集成 + 合规校验全绿 |

> **可选性能演进里程碑（非强制串行链） — Slice B4**：GPU 侧着色器合成与 NV12 平面纹理直出 ABI v2。仅在 P0/B3 真实 4×1080p30 硬件实测证明 CPU 合成占满预算时触发，不阻塞主链路交付。
