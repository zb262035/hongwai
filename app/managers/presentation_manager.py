"""演示模式：固定台词脚本驱动 PPT 帧级同步（页码 + 动画步数）。

竞赛场景设计:
- 台词固定且顺序 → 锚点候选集永远只有"下一段"，单候选可用宽松阈值,
  长句容错远优于全量绑定互比
- 声纹门控由识别管线保证（仅注册用户进入本管理器）
- 非台词内容匹配不上任何候选 → 静默忽略，不会误翻页
- 状态机: active + pointer(当前已完成的段序号, -1 表示尚未开始)

扩展能力:
- 物理翻页漂移对齐: 后台轮询实际 (页,步), 演讲者用翻页器手动推进后
  自动重锚进度 (连续两次采样一致才生效, 过滤语音跳转的瞬态)
- 排练生成脚本: 排练时记录 转录流 + 翻页事件 两条时间线, 结束后对齐
  自动生成 段落/页码/步数 + 区分度优选锚点, 人工复核后保存
- dry_run 排练评分: 全流程匹配记分但不实际跳转, 赛前暴露弱锚点
- 边际命中提示: 等待段得分落在阈值下方 0.10 内时上报, 导播屏可一键确认
"""
import logging
import re
import threading
import time
from difflib import SequenceMatcher

from app import storage

logger = logging.getLogger(__name__)

# 锚点归一化: 只保留中日韩文字/字母/数字 (与 listen_manager 匹配口径一致)
_NORMALIZE_RE = re.compile(r'[^一-龥a-zA-Z0-9]')

# 短锚点(<=4字)要求子串命中防误触; 长锚点默认阈值(每段可单独覆盖)
DEFAULT_THRESHOLD = 0.65
SUBSTRING_ONLY_MAX_LEN = 4

# 轮询间隔(秒): 翻页事件捕获 + 漂移对齐共用; 漂移需连续两次一致防瞬态
POLL_INTERVAL_S = 0.5
DRIFT_CONFIRM_TICKS = 2
# 边际命中的有效窗口: 超时后导播屏的"确认翻页"按钮失效
NEAR_MISS_TTL_S = 15.0
# 排练对齐: 翻页事件时刻之后仍计入上一段的转录宽限(事件由轮询发现, 晚于真实点击)
REHEARSAL_WINDOW_PAD_S = 0.8
# dry-run 统计: 得分距阈值该范围内计"险过"
NEAR_MISS_BAND = 0.10


def _normalize(text: str) -> str:
    return _NORMALIZE_RE.sub('', text or '').lower()


def _match_score(text_n: str, anchor_n: str) -> float:
    """台词锚点在长句中的健壮相似度: 子串=1.0;
    否则取 max(整句相似度, 锚点长度滑窗的最高相似度) —— 台词嵌在
    更长的自然语句中(前后带多余字)时, 整句比对会被稀释, 滑窗补足。"""
    if anchor_n in text_n:
        return 1.0
    full = SequenceMatcher(None, text_n, anchor_n).ratio()
    if len(text_n) <= len(anchor_n) + 2:
        return full  # 文本不比锚点长多少, 整句比对即可
    best_window = 0.0
    la, lt = len(anchor_n), len(text_n)
    step = max(1, la // 2)
    for i in range(0, max(1, lt - la + 1), step):
        window = text_n[i:i + la + 2]  # 略长于锚点的窗口容错
        r = SequenceMatcher(None, window, anchor_n).ratio()
        if r > best_window:
            best_window = r
            if best_window > 0.95:
                break
    return max(full, best_window)


def _char_overlap_ratio(a: str, b: str) -> float:
    """字符集合重叠率 (序列比对前的廉价预筛)。"""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(1, min(len(sa), len(sb)))


class PresentationManager:
    """演示模式状态机与锚点匹配。PPT 执行由 ListenManager 调用 PPTManager 完成。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = False
        self._active_user = None   # 演示绑定的用户; None=任意注册用户(多角色模式)
        self._current_page = None  # 进度锚点页(最近一次跳转目标); None=未锚定,首次命中不受窗口限制
        self._current_click = 0    # 进度锚点动画步
        self._window = 2           # 进度窗口页数: 前进模式下限前方N页, 窗口模式下限±N页; 0=不限
        self._forward_only = True  # 跟随前进模式: 进度只向前(目标(页,步)必须大于当前), 永不回退
        self._user_progress = {}   # username -> 该用户脚本内已命中的最大段序号(只增不减)
        self._pointer = -1          # 已到达(命中过)的最大段序号; -1=尚未开始
        self._segments = []         # [{anchor, page, click, threshold}] 内存快照
        self._last_matched = None   # 最近命中的锚点文本
        # --- 扩展状态 ---
        self._ppt_manager = None
        self._html_ppt_manager = None
        self._dry_run = False           # 排练评分: 匹配记分但不跳转
        self._voice_paused = False      # 导播屏暂停语音跟页
        self._bridge_sticky = False     # 以 HTML 桥开局: 桥断线时冻结跳转, 不回退 COM
        self._near_miss = None          # {position, anchor, page, click, score, ts}
        self._near_miss_streak = {}     # {position: 上次边际分} 连续命中且分数上升自动确认
        self._dry_run_stats = None      # {"hits":{}, "near":{}, "scores":{}, "suppressed":n, "started_at":t}
        # --- 排练录制 ---
        self._rehearsing = False
        self._rehearsal_started_at = 0.0
        self._rehearsal_events = []     # [{"t","page","click"}] 翻页事件
        self._rehearsal_transcript = [] # [{"t","text"}] 转录流
        self._rehearsal_last_state = None
        self._rehearsal_user = None
        # --- 轮询线程 (惰性启动一次, 常驻) ---
        self._poll_thread = None

    def set_managers(self, ppt_manager=None, html_ppt_manager=None):
        """注入执行层引用 (轮询实际页/步用); main.py 装配时调用一次。"""
        self._ppt_manager = ppt_manager
        self._html_ppt_manager = html_ppt_manager

    # --- 脚本管理 ---

    def get_script(self, username=None):
        with self._lock:
            if self._segments and (username is None or username == self._active_user):
                return list(self._segments)
        return storage.get_presentation_segments(username)

    def save_script(self, segments, username=''):
        # 锚点过短(<4个有效字符)时子串匹配极易误触, 保存阶段直接拦截
        for i, seg in enumerate(segments):
            anchor_n = _normalize(str(seg.get("anchor", "")))
            if len(anchor_n) < 4:
                return False, (f"第 {i + 1} 段锚点太短（归一化后仅 {len(anchor_n)} 字，"
                               f"至少 4 字，建议 6~12 字独有片段）")
        warnings = self._validate_script(segments)
        ok, msg = storage.save_presentation_segments(segments, username)
        if ok:
            with self._lock:
                if self._active_user == username or self._active_user is None:
                    self._segments = storage.get_presentation_segments(username)
            if warnings:
                msg = f"{msg}；注意: {'; '.join(warnings[:3])}"
        return ok, msg

    def _validate_script(self, segments):
        """保存前质量告警(不阻断): 页序倒置 / 锚点彼此过于相似。"""
        warnings = []
        prev_page = None
        for i, seg in enumerate(segments):
            try:
                pg = int(seg.get("page"))
            except (TypeError, ValueError):
                continue
            if prev_page is not None and pg < prev_page:
                warnings.append(f"第{i + 1}段目标页({pg})小于第{i}段({prev_page})，若非回跳设计请检查")
            prev_page = pg
        anchors = [(i, _normalize(str(s.get("anchor", "")))) for i, s in enumerate(segments)]
        seen_warn = set()
        for ai, (i, a) in enumerate(anchors):
            if len(a) < 4:
                continue
            for j, b in anchors[ai + 1:]:
                if len(b) < 4 or (i, j) in seen_warn:
                    continue
                if _char_overlap_ratio(a, b) < 0.4:
                    continue  # 廉价预筛: 重叠太低不可能相似
                if _match_score(b, a) > 0.8:
                    warnings.append(f"第{i + 1}段与第{j + 1}段锚点过于相似，易互相误触")
                    seen_warn.add((i, j))
                    break
        return warnings

    # --- 演示控制 ---

    def start(self, username=None, position=None, window=None, forward_only=None,
              dry_run=None):
        """开启演示(总开关)。

        username=None: 多角色模式, 任意注册用户按声纹匹配自己的台词;
        username 指定: 仅该用户可触发。
        window: 进度窗口页数(0=不限制), 默认沿用上次设置(初始 2)。
        forward_only: True=跟随前进(进度只向前, 永不回退); False=窗口对称模式。
        dry_run: True=排练评分模式(匹配记分, 不实际跳转)。
        """
        if window is not None:
            self._window = max(0, int(window))
        if forward_only is not None:
            self._forward_only = bool(forward_only)
        if dry_run is not None:
            self._dry_run = bool(dry_run)
        segs = None
        if username:
            segs = self.get_script(username)
            if not segs:
                return False, f"用户「{username}」的台词脚本为空，请先添加并保存"
        if position is None:
            position = 0
        html = self._html_ppt_manager
        with self._lock:
            self._active = True
            self._active_user = username or None
            self._pointer = -1
            self._user_progress = {}    # 进度只向前: 每轮演示重新累计
            self._current_page = None   # 未锚定: 首次命中不限窗口, 之后按窗口收敛
            self._current_click = 0
            self._voice_paused = False
            self._near_miss = None
            self._near_miss_streak = {}
            # 桥粘性: 以桥开局则中途断线冻结跳转, 静默回退 COM 可能误控另一份 PPT
            self._bridge_sticky = bool(html is not None and html.connected)
            if self._dry_run:
                self._dry_run_stats = {"hits": {}, "near": {}, "scores": {},
                                       "suppressed": 0, "started_at": time.time()}
            else:
                self._dry_run_stats = None
            if segs:
                position = max(0, min(int(position), len(segs) - 1))
                self._pointer = position - 1
                self._segments = segs
        self._ensure_poller()
        who = username or "任意注册用户(按声纹区分角色)"
        mode = "排练评分(不跳转)" if self._dry_run else "正式"
        logger.info(f"Presentation mode started for {who}, window={self._window}, "
                    f"dry_run={self._dry_run}, bridge_sticky={self._bridge_sticky}")
        return True, (f"演示总开关已开启（{mode}）：{who}，进度窗口 ±{self._window} 页"
                      "。演示模式期间常规页码绑定不参与跳页，IR 口令不受影响")

    def stop(self):
        with self._lock:
            self._active = False
            self._active_user = None
            self._bridge_sticky = False
            self._voice_paused = False
            self._near_miss = None
            self._near_miss_streak = {}
            self._dry_run_stats = None  # 统计随演示关闭; 报表应在关闭前经 dry_run_report 获取
        logger.info("Presentation mode stopped")
        return True, "演示模式已结束"

    def resync(self, position):
        """手动重同步: 指定当前应等待的段（评委打断/跳讲后修复用）。"""
        segs = self.get_script(self._active_user)
        if not segs:
            return False, "台词脚本为空"
        position = max(0, min(int(position), len(segs) - 1))
        with self._lock:
            self._pointer = position - 1
            self._near_miss = None
            self._near_miss_streak = {}
        return True, f"已重同步：等待第 {position + 1} 段「{segs[position]['anchor'][:12]}…」"

    def set_voice_paused(self, paused):
        """导播屏一键暂停/恢复语音跟页 (IR 等其他动作不受影响)。"""
        with self._lock:
            self._voice_paused = bool(paused)
        return True, "语音跟页已暂停" if paused else "语音跟页已恢复"

    def confirm_near_miss(self):
        """导播屏确认一次边际命中: 按已记录的等待段直接视为命中并跳转。
        超时(NEAR_MISS_TTL_S)或已被新命中覆盖后返回 None。"""
        with self._lock:
            nm = self._near_miss
            if not nm or time.time() - nm["ts"] > NEAR_MISS_TTL_S:
                return None
            segs = self._segments
            pos = nm["position"]
            if not (0 <= pos < len(segs)):
                return None
            seg = dict(segs[pos])
            seg["position"] = pos
            self._pointer = max(self._pointer, pos)
            speaker = self._active_user or ''
            if speaker:
                self._user_progress[speaker] = max(
                    self._user_progress.get(speaker, -1), pos)
            self._last_matched = seg["anchor"]
            self._current_page = int(seg["page"])
            self._current_click = int(seg.get("click", 0))
            self._near_miss = None
        logger.info(f"[演示] 边际命中人工确认: 段{pos + 1} 「{seg['anchor'][:16]}…」"
                    f"score={nm['score']:.2f} -> 第{seg['page']}页第{seg.get('click', 0)}步")
        return seg

    @property
    def active(self) -> bool:
        return self._active

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @property
    def rehearsing(self) -> bool:
        return self._rehearsing

    @property
    def bridge_sticky(self) -> bool:
        return self._bridge_sticky

    def dry_run_report(self):
        with self._lock:
            if not self._dry_run_stats:
                return {"active": False}
            stats = self._dry_run_stats
            return {"active": True,
                    "elapsed_s": round(time.time() - stats["started_at"], 1),
                    "hits": dict(stats["hits"]),
                    "near": dict(stats["near"]),
                    "scores": {k: round(v, 3) for k, v in stats["scores"].items()},
                    "suppressed": stats["suppressed"]}

    def status(self):
        segs = self.get_script(self._active_user)
        # 全用户进度汇总(进度条数据): 只统计有台词的用户
        try:
            all_segs = storage.get_presentation_segments()
            totals = {}
            for s in all_segs:
                totals[s["username"]] = totals.get(s["username"], 0) + 1
            with self._lock:
                users_progress = []
                for u, t in sorted(totals.items()):
                    done = max(0, self._user_progress.get(u, -1) + 1)
                    entry = {"username": u, "total": t, "done": done}
                    # 该用户脚本的"下一段"(导播屏提词用)
                    if done < t:
                        usegs = storage.get_presentation_segments(u)
                        if done < len(usegs):
                            nxt = usegs[done]
                            entry["waiting_anchor"] = nxt["anchor"]
                            entry["waiting_page"] = nxt["page"]
                            entry["waiting_click"] = nxt.get("click", 0)
                    users_progress.append(entry)
        except Exception:
            users_progress = []
        with self._lock:
            pointer = self._pointer
            waiting = pointer + 1
            near_miss = dict(self._near_miss) if self._near_miss else None
            rehearsal = {
                "active": self._rehearsing,
                "elapsed_s": round(time.time() - self._rehearsal_started_at, 1)
                             if self._rehearsing else 0,
                "events": len(self._rehearsal_events),
                "utterances": len(self._rehearsal_transcript),
            }
            extra = {
                "dry_run": self._dry_run,
                "voice_paused": self._voice_paused,
                "bridge_sticky": self._bridge_sticky,
            }
        bridge = None
        if self._html_ppt_manager is not None:
            bridge = self._html_ppt_manager.get_status()
        result = {
            "active": self._active,
            "user": self._active_user,
            "window": self._window,
            "forward_only": self._forward_only,
            "current_page": self._current_page,
            "current_click": self._current_click,
            "total": len(segs),
            "waiting": waiting,                      # 正在等待的段序号
            "waiting_anchor": segs[waiting]["anchor"] if 0 <= waiting < len(segs) else None,
            "waiting_target": ({"page": segs[waiting]["page"], "click": segs[waiting]["click"]}
                               if 0 <= waiting < len(segs) else None),
            "current": pointer,                      # 已到达的段序号
            "current_target": ({"page": segs[pointer]["page"], "click": segs[pointer]["click"]}
                               if 0 <= pointer < len(segs) else None),
            "last_matched": self._last_matched,
            "users": users_progress,
            "near_miss": near_miss,
            "rehearsal": rehearsal,
            "bridge": bridge,
        }
        result.update(extra)
        return result

    def on_manual_jump(self, page=None):
        """手动步进/跳页后同步进度锚: page 已知则锚定, 否则清除锚点
        (下次语音命中不限窗口, 重新对齐进度)。"""
        with self._lock:
            self._current_page = int(page) if page else None
            self._current_click = 0

    # --- 后台轮询: 翻页事件捕获 + 物理翻页漂移对齐 ---

    def _ensure_poller(self):
        if self._poll_thread is None or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="pres-poller", daemon=True)
            self._poll_thread.start()

    def _actual_state(self, probe_com=True):
        """当前实际 (页, 步): HTML 桥状态优先, 否则 COM(不启动进程)。
        probe_com=False 时跳过 COM 探测 (轮询降频用, 桥在线时无需每 tick 查 COM)。"""
        if self._html_ppt_manager is not None and self._html_ppt_manager.connected:
            st = self._html_ppt_manager.get_status()
            if st.get("page"):
                try:
                    return int(st["page"]), int(st.get("step") or 0)
                except (TypeError, ValueError):
                    pass
        if probe_com and self._ppt_manager is not None:
            st = self._ppt_manager.get_status()
            if st.get("running") and st.get("slideshow_active") and st.get("current_slide"):
                try:
                    return int(st["current_slide"]), int(st.get("click_index") or 0)
                except (TypeError, ValueError):
                    pass
        return None

    def _poll_loop(self):
        while True:
            time.sleep(POLL_INTERVAL_S)
            try:
                self._poll_once()
            except Exception as e:
                logger.warning(f"presentation poller error: {e}")

    def _poll_once(self):
        """单次轮询: 排练翻页事件捕获 + 演示中物理翻页漂移对齐。
        COM 探测每 4 tick(2s) 一次: 有实例线程缓存后仍是一次跨套调用,
        桥在线时本就跳过; 降频进一步省开销, 漂移确认(2 tick)节奏不变。"""
        if not (self._active or self._rehearsing):
            return
        self._poll_tick = getattr(self, "_poll_tick", 0) + 1
        state = self._actual_state(probe_com=(self._poll_tick % 4 == 1))
        now = time.time()
        if state is None:
            return
        page, step = state
        with self._lock:
            # 排练: 记录翻页事件 (状态变化才记)
            if self._rehearsing:
                if (self._rehearsal_last_state is not None
                        and (page, step) != self._rehearsal_last_state):
                    self._rehearsal_events.append(
                        {"t": now, "page": page, "click": step})
                self._rehearsal_last_state = (page, step)
            # 漂移对齐: 实际页 != 进度锚, 连续 DRIFT_CONFIRM_TICKS 次一致才重锚
            # (两次确认过滤语音跳转后实际页尚未更新的瞬态)
            if (self._active and not self._dry_run
                    and self._current_page is not None
                    and page != self._current_page):
                if getattr(self, "_drift_page", None) == page:
                    self._drift_ticks = getattr(self, "_drift_ticks", 0) + 1
                else:
                    self._drift_page = page
                    self._drift_ticks = 1
                if self._drift_ticks >= DRIFT_CONFIRM_TICKS:
                    logger.info(f"[演示] 检测到手动翻页: 进度锚 第{self._current_page}页"
                                f" -> 实际 第{page}页, 自动重锚")
                    self._current_page = page
                    self._current_click = 0
                    self._drift_ticks = 0
                    self._drift_page = None
            else:
                self._drift_ticks = 0
                self._drift_page = None

    # --- 排练生成脚本 ---

    def start_rehearsal(self, username=None):
        if self._rehearsing:
            return False, "已在排练中"
        with self._lock:
            self._rehearsing = True
            self._rehearsal_started_at = time.time()
            self._rehearsal_events = []
            self._rehearsal_transcript = []
            self._rehearsal_last_state = None
            self._rehearsal_user = username or None
        self._ensure_poller()
        logger.info(f"Rehearsal recording started (user={username or '任意'})")
        return True, "排练录制已开始：正常讲一遍并手动翻页，结束后点「生成脚本」"

    def stop_rehearsal(self):
        with self._lock:
            if not self._rehearsing:
                return False, None
            self._rehearsing = False
            events = list(self._rehearsal_events)
            transcript = list(self._rehearsal_transcript)
            self._rehearsal_events = []
            self._rehearsal_transcript = []
            self._rehearsal_last_state = None
        segments = self._build_script_from_rehearsal(events, transcript)
        logger.info(f"Rehearsal finished: {len(events)} page events, "
                    f"{len(transcript)} utterances -> {len(segments)} segments")
        return True, {"segments": segments,
                      "events": len(events), "utterances": len(transcript)}

    def rehearsal_status(self):
        with self._lock:
            if not self._rehearsing:
                return {"active": False}
            last = self._rehearsal_transcript[-1]["text"] if self._rehearsal_transcript else None
            return {"active": True,
                    "elapsed_s": round(time.time() - self._rehearsal_started_at, 1),
                    "events": len(self._rehearsal_events),
                    "utterances": len(self._rehearsal_transcript),
                    "last_text": last}

    def record_utterance(self, text, username=None):
        """识别管线回调: 排练中喂入转录文本 (带完成时间戳)。"""
        if not self._rehearsing or not text or not text.strip():
            return
        with self._lock:
            self._rehearsal_transcript.append(
                {"t": time.time(), "text": text.strip()})

    def _build_script_from_rehearsal(self, events, transcript):
        """对齐翻页事件与转录流: 每次翻页 = 一段, 锚点 = 该次翻页前说过的内容,
        目标 = 翻页后的 (页, 步)。锚点由区分度算法自动优选, 人工可再改。"""
        if not events:
            return []
        segments = []
        texts = []
        prev_t = None
        # 基线状态是排练开始时的页, 首次翻页前的发言属于第一段
        for ev in events:
            t = ev["t"]
            lo = prev_t if prev_t is not None else float('-inf')
            # 事件由 0.5s 轮询发现, 晚于真实点击; 稍放宽右边界捕捉刚说完的句子
            window_texts = [u["text"] for u in transcript
                            if lo < u["t"] <= t + REHEARSAL_WINDOW_PAD_S]
            joined = ' '.join(window_texts).strip()
            texts.append(joined)
            segments.append({"anchor": "", "page": int(ev["page"]),
                             "click": int(ev.get("click", 0)),
                             "threshold": DEFAULT_THRESHOLD,
                             "_text": joined})
            prev_t = t
        # 区分度优选锚点 (与其余段文本越不相似越好)
        for i, seg in enumerate(segments):
            others = [t for j, t in enumerate(texts) if j != i and t]
            seg["anchor"] = self._pick_anchor(seg["_text"], others)
            del seg["_text"]
        return segments

    def _pick_anchor(self, text, others):
        """从候选原文中挑选区分度最高的 6~12 字窗口:
        得分 = 与其余所有段文本的最大相似度, 取最小者 (越独有越好)。"""
        text_n = _normalize(text)
        if len(text_n) < 4:
            return ''
        other_n = [_normalize(t) for t in others if t]
        best, best_worst = '', None
        for L in (10, 8, 12, 6):
            if len(text_n) < L:
                continue
            step = max(1, L // 3)
            for i in range(0, len(text_n) - L + 1, step):
                cand = text_n[i:i + L]
                worst = 0.0
                for ot in other_n:
                    if _char_overlap_ratio(cand, ot) < 0.3:
                        continue  # 廉价预筛
                    s = _match_score(ot, cand)
                    if s > worst:
                        worst = s
                        if worst >= 0.9:
                            break
                if best_worst is None or worst < best_worst:
                    best, best_worst = cand, worst
            if best and best_worst is not None and best_worst <= 0.5:
                break  # 已足够独特
        return best

    # --- 锚点匹配 (识别管线回调) ---

    def handle_live_text(self, live_text: str, username: str = None):
        """流式字幕的锚点先行命中 (2pass pass-1): 锚点完整出现在当前句
        增量文本中即视为该段已念到, 立即跳转 —— 不等断句/SenseVoice/声纹。

        - 包含式判定 (子串 = 命中), 不做模糊分: 半句文本的相似度不可靠;
        - dry_run / voice_paused / 角色隔离 / 窗口与 forward_only 约束
          与 handle_text 一致 (无近期说话人时多角色模式不先行, 留给 pass-2);
        - 进度状态更新与 handle_text 相同; pass-2 对同段的重复匹配会被
          forward_only/页相同去重自然吸收。

        Returns: 命中段 dict (含 position, live=True) 或 None。
        """
        with self._lock:
            if not self._active or self._voice_paused or self._dry_run:
                return None
            if self._active_user is not None and username != self._active_user:
                return None
            current_page = self._current_page
            current_click = self._current_click
            window = self._window

        segs = self.get_script(self._active_user or username)
        text_n = _normalize(live_text)
        if not text_n or not segs:
            return None
        for idx, seg in enumerate(segs):
            anchor_n = _normalize(seg["anchor"])
            if not anchor_n or anchor_n not in text_n:
                continue
            seg_page, seg_click = int(seg["page"]), int(seg.get("click", 0))
            if current_page is not None:
                if window > 0:
                    if self._forward_only:
                        if seg_page > current_page + window:
                            continue
                    elif abs(seg_page - current_page) > window:
                        continue
                if self._forward_only and (seg_page, seg_click) <= (current_page, current_click):
                    continue
            with self._lock:
                self._pointer = max(self._pointer, idx)
                speaker = username or self._active_user or ''
                if speaker:
                    self._user_progress[speaker] = max(
                        self._user_progress.get(speaker, -1), idx)
                self._last_matched = seg["anchor"]
                self._current_page = seg_page
                self._current_click = seg_click
                self._near_miss = None
                self._near_miss_streak.pop(idx, None)
            seg_hit = dict(seg)
            seg_hit["position"] = idx
            seg_hit["live"] = True
            logger.info(f"[演示] 流式锚点先行命中 段{idx + 1}/{len(segs)} "
                        f"「{seg['anchor'][:16]}…」-> 第{seg_page}页 第{seg_click}步")
            return seg_hit
        return None

    def handle_text(self, text: str, username: str = None):
        """全段扫描匹配: 每段按自己的阈值判断, 取最高分命中。

        - 子串命中 = 满分 1.0（必过该段阈值）
        - 否则 SequenceMatcher 相似度 >= 该段阈值
        - 短锚点(归一化<=4字)只认子串, 防误触
        - 多段同时命中取分数最高者; 指针单调推进到 max(已到达, 命中段)
        - dry_run 模式: 照常命中/记分, 返回段带 dry_run 标志由调用方抑制跳转

        Returns:
            (matched: bool, segment: dict|None)  segment 含 anchor/page/click/position
        """
        with self._lock:
            if not self._active:
                return False, None
            if self._voice_paused:
                return False, None  # 导播屏暂停语音跟页
            if self._active_user is not None and username != self._active_user:
                return False, None  # 绑定指定用户时, 其他声纹不触发
            current_page = self._current_page
            window = self._window
            waiting_idx = self._pointer + 1
            stats = self._dry_run_stats

        # 多角色模式: 按说话者声纹取其自己的台词(角色隔离)
        segs = self.get_script(self._active_user or username)
        text_n = _normalize(text)
        if not text_n or not segs:
            return False, None

        best = None  # (score, seg_with_pos)
        scored = {}  # position -> 本次得分 (边际命中判定用)
        for idx, seg in enumerate(segs):
            seg_page, seg_click = int(seg["page"]), int(seg.get("click", 0))
            if current_page is not None:
                if window > 0:
                    if self._forward_only:
                        # 跟随前进: 目标必须在进度前方 window 页以内
                        if seg_page > current_page + window:
                            continue
                    elif abs(seg_page - current_page) > window:
                        continue
                if self._forward_only:
                    # 进度只向前: (页,步) 必须严格大于当前进度, 永不回退
                    if (seg_page, seg_click) <= (current_page, self._current_click):
                        continue
            anchor_n = _normalize(seg["anchor"])
            if not anchor_n:
                continue
            threshold = float(seg.get("threshold", DEFAULT_THRESHOLD))
            if len(anchor_n) <= SUBSTRING_ONLY_MAX_LEN:
                score = 1.0 if anchor_n in text_n else 0.0
            else:
                score = _match_score(text_n, anchor_n)
            scored[idx] = score
            if score >= threshold and (best is None or score > best[0]):
                seg_hit = dict(seg)
                seg_hit["position"] = idx
                best = (score, seg_hit)

        if best is None:
            # 边际命中: 等待段得分落在阈值下方 NEAR_MISS_BAND 内 -> 上报导播屏;
            # 同一段连续两次边际且分数不降 -> 自动确认视为命中 (省导播手点确认)
            # 仅限绑定了用户的模式: 多角色下 waiting_idx 是全局指针, 与说话者
            # 自己的脚本索引不对应, 会产生错误的边际提示
            if waiting_idx in scored and self._active_user is not None:
                wseg = segs[waiting_idx] if 0 <= waiting_idx < len(segs) else None
                wth = float(wseg.get("threshold", DEFAULT_THRESHOLD)) if wseg else None
                wscore = scored[waiting_idx]
                if wseg and wth is not None and (wth - NEAR_MISS_BAND) <= wscore < wth:
                    prev_score = self._near_miss_streak.get(waiting_idx)
                    if prev_score is not None and wscore >= prev_score:
                        # 连续第二次且分数不降: 判定说话人确实在念这段
                        seg_hit = dict(wseg)
                        seg_hit["position"] = waiting_idx
                        seg_hit["auto_confirmed"] = True
                        best = (wth, seg_hit)  # 落入下方正常命中处理
                    else:
                        with self._lock:
                            self._near_miss = {"position": waiting_idx,
                                               "anchor": wseg["anchor"],
                                               "page": int(wseg["page"]),
                                               "click": int(wseg.get("click", 0)),
                                               "score": round(wscore, 3),
                                               "ts": time.time()}
                        if stats is not None:
                            stats["near"][waiting_idx] = stats["near"].get(waiting_idx, 0) + 1
                    self._near_miss_streak[waiting_idx] = wscore
            if best is None:
                return False, None

        score, seg = best
        with self._lock:
            if not self._active:
                return False, None
            # 进度单调推进(重复讲旧段不回退显示), 演示跳转仍按命中段
            self._pointer = max(self._pointer, seg["position"])
            self._near_miss_streak.pop(seg["position"], None)
            # 该用户自身进度: 只向前(max), 重复讲旧段不回退
            speaker = username or self._active_user or ''
            if speaker:
                self._user_progress[speaker] = max(
                    self._user_progress.get(speaker, -1), seg["position"])
            self._last_matched = seg["anchor"]
            self._current_page = int(seg["page"])  # 锚定进度, 窗口随之前移
            self._current_click = int(seg.get("click", 0))
            self._near_miss = None  # 新命中覆盖旧的边际提示
            stats = self._dry_run_stats
            if stats is not None:
                pos = seg["position"]
                stats["hits"][pos] = stats["hits"].get(pos, 0) + 1
                stats["scores"][pos] = max(stats["scores"].get(pos, 0), score)
                stats["suppressed"] += 1
                seg["dry_run"] = True

        logger.info(f"[演示] 锚点命中 段{seg['position'] + 1}/{len(segs)} "
                    f"「{seg['anchor'][:16]}…」score={score:.2f} "
                    f"-> 第{seg['page']}页 第{seg['click']}步"
                    f"{' (排练不跳转)' if seg.get('dry_run') else ''}")
        return True, seg
