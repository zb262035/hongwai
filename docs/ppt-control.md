# 2026-12-11 跟页行为

- 脚本台词由流式字幕先行匹配，断句后的完整转写可补判。两路都按关键词跟页，成功回执才提交锚点。TV2「看大屏幕」、常规绑定和「上一页 / 下一页」仍处理说话人归属。「跟页时启用声纹翻页口令」控制自动跟页期间的相对口令。
- 默认允许前进 2 页。少翻一页时，可以用后续页的完整关键词接续。超出所选窗口、已用或落在实际页之前的关键词不会发出跳页指令。导播确认实际页回退后，从该页重算进度并丢弃旧的待执行锚点。
- 正式脚本优先选清晰、可重复的 6–8 字短语。流式仍要求完整关键词。断句后的四字词在当前等待的下一页容许一次同音替换。近音只提示人工确认，例如「自己完成」对「自检完成」。跳过一页或更多页仍需要完整词。
- 等待段的长词连续两次接近阈值时，两次须是相邻的句尾识别、间隔不超过 15 秒，且第二次分数至少达到第一次，才会自动确认。中途出现其他句子、暂停、手动操作或页码变化后，都需重新累计。导播仍可在提示有效期内手动确认。
- 演练时先选择并绑定 PPT 后端，再从第 1 页测试开场词和回翻。遇到漏页可说下一页的完整锚点接续。导播也可手动翻到应到页后继续。

下方为早期架构记录。

# H0 开发副本变更（2026-11-16）

当前执行与状态读取统一经 PresentationRouter；启动后必须在页面顶部显式选择 native/html，断线不切换后端，跟页开启时禁止切换后端。下文关于“HTML在线优先、COM自动回退”的历史描述不再适用。当前只固定后端类型，尚未实现具体文稿身份锁定。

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
| `PPTManager` | 原生 PowerPoint 控制 + 常规绑定匹配 | COM 会话 `_ppt_com` 上下文自动 CoInit；状态查询绝不启动进程（`allow_launch=False`），用户主动跳页才允许 Dispatch 拉起，且进程原本没跑才 Quit 防幽灵；兼容 WPS 演示（ProgID 依次探测 `PowerPoint.Application`/`KWPP.Application`/`wpp.Application`）；**WPS 集成外壳的关键坑**：ProgID ROT 里是 `Presentations=0` 的空壳，真实文档只以文件 moniker 注册——`_get_ppt_instance` 会枚举 ROT 文档项，从 `doc.Application` 反查到真正的宿主实例（实测可见文稿/编辑页/放映窗口）；无放映时回退编辑模式（`ActiveWindow.View` 读当前页、`GotoSlide` 切页），不强行拉放映；`Presentations=0` 的实例不缓存（空壳会挡住真实例） |
| `HtmlPptManager` | HTML 演示页的 WebSocket 桥 | 演示页内嵌 `static/ppt-bridge.js` 连 `/ws/ppt_bridge`；命令用 `run_coroutine_threadsafe` 从管线线程调度到事件循环；持有最近状态回报(页/步/总数) |
| `PresentationManager` | 演示模式的"大脑"：脚本、锚点匹配、进度、排练 | 与"被谁控制"无关——跳转最终也走 `_ppt_goto` |

## 三、执行路由 `_ppt_goto`（listen_manager.py:210）

优先级顺序（这是最容易混淆的地方）：

1. **桥粘性冻结**：演示模式以 HTML 桥开局（`bridge_sticky=True`）后桥断线 → **跳转冻结**，返回失败等待桥重连。为什么不静默回退 COM？——机器上可能同时开着另一份原生 PPT，回退会误控那份。
2. **桥在线** → `html_ppt_manager.goto_state(page, click)`（演示页自己负责跳页+步进到位）。
3. **桥不在线且无粘性** → 原生 PPT：`click > 0` 用 `goto_state`（页+动画步），否则 `jump_to_page`。

状态读取同样桥优先：`PresentationManager._actual_state()` 先问桥，再探测 COM（不启动进程）。
**放映中和编辑模式（WPS 不开放映直接讲）都算有效实际状态**，漂移对齐/排练翻页事件在编辑模式下照常工作。

## 四、路径 A：演示模式（台词锚点驱动）

**开启后接管 PPT 跳转，常规页码绑定不再参与**（IR 绑定不受影响，"请看大屏幕"照常工作）。

**数据**：`presentation_segments` 表，每段 `{anchor 锚点文本, page, click, threshold, username}`。
**单一关键词时间线**：全部讲者的段合并为一条按页码排序的时间线（`_merged`），
**识别只认关键词、不区分说话人**（不需要声纹，username 仅用于进度条归属展示）。
保存时自动按页码稳定排序（同页保持原相对顺序）。

**严格逐段推进**：单一进度指针 `_progress`（已命中的最大合并段序，只增不减）——
- 已用过的关键词**永不复燃**（复讲/别人念都无动作）；
- 页码只向前：目标页须在当前实际页（`_deck_page`）前方 0~window 页（默认 1），
  **第一步到第二步，绝不第一步跳到第四步**；window=0 不限页时仍只向前；
- 人工翻页（翻页笔）经漂移确认同步到实际页，并把翻过的页里未命中的段标记跳过。

**脚本管理界面**：主控台有「📋 全部显示」视图——所有讲者的段落合并为一张表、按页码排序，
每行可在「角色」列改归属（仅用于进度条归属展示），经 `POST /api/presentation/script/all`
（`save_script_bulk`）批量写回；只重写 payload 中出现的用户，缺角色/角色未注册会被拒绝。
导播台与主控台均有 **PPT 页码总进度条**（实际页/总页数），另有各角色进度条（按其台词的
完成数展示）。状态里的 `next_up` 是**下一个待说关键字**：合并时间线中进度之后、
页码严格大于当前实际页的第一段（带角色）——当前页自己的未念段不展示（其切换任务
已被人工翻页完成）。

**PPT 联动自动录音 / 自动开演示**：`ListenManager` 的 `ppt-watch` 看门狗线程每 3s 探测一次
PowerPoint/WPS 是否有打开的文稿（`AUTO_LISTEN_WITH_PPT`，只探测绝不拉起进程），
检测到即自动开启服务器监听，无需手动点「开始监听」；反向联动：**服务器监听开启时也会自动
开启演示模式**（`_auto_start_presentation`，多角色 + 按页码跟页，PPT 已打开才触发；
一次性闩保证手动关闭不被反抢，PPT 关闭或监听重新开启时闩复位，覆盖先开录音后开 PPT 的时序）；
手动停止监听后同一份 PPT 不再自动重启，关闭 PPT 后全部复位。

**匹配 `handle_text`**：
- 合并时间线全段扫描，每段用**自己的阈值**（默认 0.65）；
- 锚点是当前文本的子串 = 满分 1.0；否则 SequenceMatcher 相似度（整句 + 滑窗取大）；
- **短锚点（≤4 字）只认子串**，防误触；
- 多段同时命中取最高分；
- **严格逐段推进**：已用过的段（`idx <= _progress`）不复燃；目标页须在当前实际页
  前方 0~window 页（默认 1，window=0 不限页仍只向前）——**第一步到第二步，
  绝不第一步跳到第四步**；
- 进度单调推进：`_progress` 只走 max，重复讲旧段无动作；
- 未过阈值但落在 NEAR_MISS_BAND 内 → **边际命中**上报导播台（console.html），人工点确认可 `confirm_near_miss()` 补跳；**同一段连续两次边际且分数不降 → 自动确认**；
- `voice_paused`：导播台可暂停语音跟页（人手翻页时用）。

**流式先行命中 `handle_live_text`**（2pass pass-1 加速）：
- 演示模式下，流式字幕增量文本里**锚点完整出现即跳转**（包含式判定，不做模糊分），不等断句/SenseVoice/声纹；
- dry_run / voice_paused / 严格逐段推进约束与 handle_text 一致；只认关键词不区分说话人；
- pass-2 对同段的重复匹配被 forward_only 和"同页不重跳"自然吸收；每句最多先行一次（listen 循环 `live_anchored` 标志）。

**后台轮询线程**（0.5s，常驻）：
- **漂移对齐 + 全局页码进度**：实际页与参考进度（`_deck_page`，退而取当前讲者锚）连续 DRIFT_CONFIRM_TICKS 次不一致 → 判定人工翻页（**翻页笔/鼠标/键盘在全屏放映中的翻页同样适用**——检测的是放映的实际页码本身），把实际页采纳为新的 `_deck_page` 并重锚当前讲者（两次确认是为了过滤"语音刚跳转、实际页还没更新"的瞬态；COM 探测每 1s 一次，同步最迟 ~1s）；
- **排练录制**：记录翻页事件 + 转录流。

**dry_run 排练评分模式**：照常匹配记分但不跳转，报表 `dry_run_report()`。

**resync 重同步**：多角色下作用于最近命中的讲者，也可带 `username` 指定（`PresentationPositionRequest.username`）；重同步会清掉该讲者的进度锚并把钳制基准设为等待段页码，等待段不受旧的只前进锚限制（重同步本就是为了往回找）。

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
- **"两个人换着讲怎么防串台？"** → 匹配只认关键词、不区分说话人；严格逐段推进（关键词一次生效、页码只向前 +1）天然防串台——谁的词到页码谁念都一样。
- **"评委打断了怎么办？"** → 导播台 resync 指定当前应等待的段；物理翻页也会被轮询自动重锚。
