# PPT 控制架构梳理

> 2026-09-10 依代码重写（原文档已失）。对应代码：`app/managers/ppt_manager.py`、
> `html_ppt_manager.py`、`presentation_manager.py`、`listen_manager._ppt_goto`。

## 一、总览：一个路由入口，两种被控对象，两种"何时跳"的逻辑

```
语音 → ASR 文本 → 说话人识别
                     │
        ┌────────────┴─────────────┐
        │ A. 演示模式(激活时)        │ B. 常规模式
        │ PresentationManager       │ PPTManager.match_ppt_prompt
        │ 台词锚点 → (页, 步)        │ 用户绑定提示词 → (页, 步)
        └────────────┬─────────────┘
                     ▼
        listen_manager._ppt_goto(page, click)   ← 唯一执行路由
                     │
        ① 桥开局且桥断线 → 冻结不跳（防误控）
        ② HTML 桥在线   → HtmlPptManager.goto_state (WebSocket)
        ③ 否则          → PPTManager (PowerPoint COM)
```

## 二、三个管理器各管什么

| 管理器 | 职责 | 关键点 |
|---|---|---|
| `PPTManager` | 原生 PowerPoint 控制 + 常规绑定匹配 | COM 会话 `_ppt_com` 上下文自动 CoInit；状态查询绝不启动进程（`allow_launch=False`），用户主动跳页才允许 Dispatch 拉起，且无文稿立即 Quit 防幽灵进程 |
| `HtmlPptManager` | HTML 演示页的 WebSocket 桥 | 演示页内嵌 `static/ppt-bridge.js` 连 `/ws/ppt_bridge`；命令用 `run_coroutine_threadsafe` 从管线线程调度到事件循环；持有最近状态回报(页/步/总数) |
| `PresentationManager` | 演示模式的"大脑"：脚本、锚点匹配、进度、排练 | 与"被谁控制"无关——跳转最终也走 `_ppt_goto` |

## 三、执行路由 `_ppt_goto`（listen_manager.py:210）

优先级顺序（这是最容易混淆的地方）：

1. **桥粘性冻结**：演示模式以 HTML 桥开局（`bridge_sticky=True`）后桥断线 → **跳转冻结**，返回失败等待桥重连。为什么不静默回退 COM？——机器上可能同时开着另一份原生 PPT，回退会误控那份。
2. **桥在线** → `html_ppt_manager.goto_state(page, click)`（演示页自己负责跳页+步进到位）。
3. **桥不在线且无粘性** → 原生 PPT：`click > 0` 用 `goto_state`（页+动画步），否则 `jump_to_page`。

状态读取同样桥优先：`PresentationManager._actual_state()` 先问桥，再探测 COM（不启动进程）。

## 四、路径 A：演示模式（台词锚点驱动）

**开启后接管 PPT 跳转，常规页码绑定不再参与**（IR 绑定不受影响，"请看大屏幕"照常工作）。

**数据**：`presentation_segments` 表，每段 `{anchor 锚点文本, page, click, threshold, username}`。
多角色模式按 username 各存一份脚本，命中时**声纹角色隔离**（别人念你的台词不触发）。

**匹配 `handle_text`**：
- 全段扫描，每段用**自己的阈值**（默认 0.65）；
- 锚点是当前文本的子串 = 满分 1.0；否则 SequenceMatcher 相似度（整句 + 滑窗取大）；
- **短锚点（≤4 字）只认子串**，防误触；
- 多段同时命中取最高分；
- **窗口约束**：目标段须在当前进度 ±window 页内；`forward_only` 时 (页,步) 必须严格大于当前进度——永不回退，防误念旧词跳回去；
- **进度单调推进**：pointer 只走 max，重复讲旧段不回退显示；
- 未过阈值但落在 NEAR_MISS_BAND 内 → **边际命中**上报导播台（console.html），人工点确认可 `confirm_near_miss()` 补跳；**同一段连续两次边际且分数不降 → 自动确认**（seg 带 `auto_confirmed` 标志）；
- `voice_paused`：导播台可暂停语音跟页（人手翻页时用）。

**流式先行命中 `handle_live_text`**（2pass pass-1 加速）：
- 演示模式下，流式字幕增量文本里**锚点完整出现即跳转**（包含式判定，不做模糊分），不等断句/SenseVoice/声纹；
- dry_run / voice_paused / 角色隔离 / 窗口 / forward_only 约束与 handle_text 一致；多角色模式下无近期识别说话人时不先行（留给 pass-2 用声纹判定）；
- pass-2 对同段的重复匹配被 forward_only 和"同页不重跳"自然吸收；每句最多先行一次（listen 循环 `live_anchored` 标志）。

**后台轮询线程**（0.5s，常驻）：
- **漂移对齐**：实际页 ≠ 进度锚连续 DRIFT_CONFIRM_TICKS 次一致 → 判定人工翻页，自动重锚（两次确认是为了过滤"语音刚跳转、实际页还没更新"的瞬态）；
- **排练录制**：记录翻页事件 + 转录流。

**dry_run 排练评分模式**：照常匹配记分但不跳转，报表 `dry_run_report()`。

## 五、路径 B：常规绑定（提示词 → 页码）

`ppt_bindings` 表：`(username, prompt, page, click)`。用户在 index.html 里给提示词绑页码。

- `match_ppt_prompt`：精确 → 子串（带否定守卫）→ 模糊（阈值 **0.8**，比 IR 的 0.7 严）；
- 与 IR 的关系：**同一提示词可以同时绑 IR + PPT**（合法设计，两个都执行）；但若本次已按另一条提示词命中 IR，则跳过 PPT（`skip_ppt`）。

## 六、排练 → 脚本流水线（演示模式的脚本是这么来的）

```
start_rehearsal()        开始排练录制
   ↓ 正常讲一遍 + 手动翻页
   ├─ poller 记翻页事件 {t, page, click}（状态变化才记）
   └─ 识别管线每句转录 record_utterance(text)
stop_rehearsal()
   ↓ _build_script_from_rehearsal:
   │   每次翻页前(时间窗 + REHEARSAL_WINDOW_PAD_S 放宽右界)的发言归该段
   │   _pick_anchor: 从段原文里挑区分度最高的 6~12 字窗口
   │   （与其余段文本的最大相似度最小化，够独特提前收敛）
save_script() → 可人工编辑 → start() 进入正式演示模式
```

## 七、交互面一览

| 页面 | 路径 | 用途 |
|---|---|---|
| index.html | `/` | 绑定管理、演示模式开关、排练 |
| console.html | `/console.html` | 导播台：实时状态、边际命中确认、暂停语音、重同步、(排练中)进度 |
| manual.html | `/sd`、`/manual.html`、独立端口 35788 | 手动兜底控制台：选用户直接发 IR / 驱动 PPT |
| html_test.html | `/html_test.html` | HTML 桥连通性测试页 |

## 八、线程模型速查

- 识别管线（executor 线程）→ `_ppt_goto` → 桥（`run_coroutine_threadsafe` 到 uvicorn 事件循环）或 COM（**实例按线程缓存** + 廉价探针校验，失效自动重建；省掉每次 GetActiveObject 的几十毫秒）；
- presentation poller：独立 daemon 线程，0.5s 一次（桥每 tick 查，COM 探测每 4 tick≈2s 一次）；
- 桥连接生命周期（attach/detach/on_status）在事件循环内，配 `threading.Lock`。

## 九、常见疑问对照

- **"为什么桥断了不回退 PowerPoint？"** → 见三-1，防误控另一份原生 PPT；桥会自动重连，期间跳转冻结。
- **"演示模式和常规绑定同时配了会怎样？"** → 演示模式激活时常规 PPT 绑定不参与；关闭演示模式后恢复常规绑定。
- **"两个人换着讲怎么防串台？"** → 脚本按 username 分角色存储，`handle_text` 里声纹不符直接忽略；进度按说话者分别累计。
- **"评委打断了怎么办？"** → 导播台 resync 指定当前应等待的段；物理翻页也会被轮询自动重锚。
