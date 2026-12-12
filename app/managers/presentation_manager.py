"""演示模式：固定台词脚本驱动 PPT 帧级同步（页码 + 动画步数）。

竞赛场景设计:
- **单一关键词时间线**: 全部讲者的台词段合并为一条按页码排序的时间线,
  识别只认关键词、不区分说话人 (不需要声纹), 谁念到就切谁的页;
- 每次顺讲每个关键词只生效一次，确认人工回翻后重播当前页及后续锚点;
  页码只向前、目标页须在当前实际页前方 0~window 页 (默认 1) ——
  第一步到第二步, 绝不第一步跳到第四步;
- 全局进度 = PPT 实际页码 (`_deck_page`): 语音命中立即更新, 翻页笔/鼠标
  人工翻页经 0.5s×2 漂移确认后采纳, 并把翻过的页里未命中的段标记跳过;
- 非台词内容匹配不上任何候选 → 静默忽略, 不会误翻页
- 状态机: active + `_progress`(合并时间线已完成的段序号, -1=尚未开始)

扩展能力:
- 物理翻页漂移对齐: 后台轮询实际 (页,步), 翻页笔手动推进后自动重锚进度
  (连续两次采样一致才生效, 过滤语音跳转的瞬态)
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
from app.textnorm import NEG_DOUBLE, NEG_SINGLE, normalize as _normalize, to_pinyin

logger = logging.getLogger(__name__)

DEFAULT_FORWARD_WINDOW = 2
DEFAULT_THRESHOLD = 0.65
SUBSTRING_ONLY_MAX_LEN = 4
# 漏字通道仅对 >=6 字的锚点启用——过短的锚点漏一字就面目全非, 极易误触。
# 阈值统一控制错误预算: 可错字数 = 可漏字数 = floor(锚点字数 × (1 - 阈值))
OMIT_MIN_ANCHOR_LEN = 6

# 轮询间隔(秒): 翻页事件捕获 + 漂移对齐共用; 漂移需连续两次一致防瞬态
POLL_INTERVAL_S = 0.5
DRIFT_CONFIRM_TICKS = 2
# 边际命中的有效窗口: 超时后导播屏的"确认翻页"按钮失效
NEAR_MISS_TTL_S = 15.0
# 排练对齐: 翻页事件时刻之后仍计入上一段的转录宽限(事件由轮询发现, 晚于真实点击)
REHEARSAL_WINDOW_PAD_S = 0.8
# dry-run 统计: 得分距阈值该范围内计"险过"
NEAR_MISS_BAND = 0.10


_PPT_NEGATIONS = NEG_DOUBLE + ('没有',) + NEG_SINGLE + ('未',)


def _negation_suffix(prefix):
    # “识别设备”“分别进行”中的“别”属于前一个词。
    if prefix.endswith(('识别', '分别', '区别', '特别', '类别', '级别', '个别', '辨别', '鉴别')):
        return ''
    return next((word for word in _PPT_NEGATIONS if prefix.endswith(word)), '')


def _contains_anchor(text, anchor):
    start = text.find(anchor)
    while start >= 0:
        if not _negation_suffix(text[:start]):
            return True
        start = text.find(anchor, start + 1)
    return False


def _short_anchor_match(text, anchor):
    """当前待翻页的四字词允许单字同音。拼音相近只交给导播确认。"""
    anchor_pinyin = None
    similar = False
    for i in range(len(text) - 3):
        word = text[i:i + 4]
        if not all('一' <= char <= '龥' for char in word) or _negation_suffix(text[:i]):
            continue
        diff = [offset for offset, (a, b) in enumerate(zip(anchor, word)) if a != b]
        if len(diff) != 1:
            continue
        anchor_pinyin = anchor_pinyin or to_pinyin(anchor).split()
        spoken = to_pinyin(word).split()
        if len(anchor_pinyin) != 4 or len(spoken) != 4:
            continue
        if spoken == anchor_pinyin:
            return True, False
        offset = diff[0]
        expected, actual = anchor_pinyin[offset], spoken[offset]
        shorter, longer = sorted((expected, actual), key=len)
        if len(shorter) >= 2 and longer.startswith(shorter):
            similar = True
    return False, similar


def _match_score(text_n: str, anchor_n: str) -> float:
    """台词锚点在长句中的健壮相似度 (错字口径): 子串=1.0;
    否则取 max(整句相似度, 锚点长度滑窗的最高相似度)。"""
    return _match_scores(text_n, anchor_n)[0]


def _match_scores(text_n: str, anchor_n: str):
    """返回 (score, matched):
    - score 错字相似度: 子串=1.0; 否则 max(整句相似度, 锚点长度滑窗最高相似度)
      —— 台词嵌在更长自然语句里时整句比对被稀释, 滑窗补足;
    - matched 说话文本按顺序覆盖的锚点字数 (漏字口径: 锚点字数 - matched
      = 漏掉的锚点字数, 对句首句尾多余字免疫)。"""
    if not anchor_n:
        return 0.0, 0
    if anchor_n in text_n:
        return 1.0, len(anchor_n)
    sm = SequenceMatcher(None, text_n, anchor_n)
    score = sm.ratio()
    matched = sum(b.size for b in sm.get_matching_blocks())
    if len(text_n) <= len(anchor_n) + 2:
        return score, matched  # 文本不比锚点长多少, 整句比对即可
    best = score
    la, lt = len(anchor_n), len(text_n)
    step = max(1, la // 2)
    for i in range(0, max(1, lt - la + 1), step):
        window = text_n[i:i + la + 2]  # 略长于锚点的窗口容错
        r = SequenceMatcher(None, window, anchor_n).ratio()
        if r > best:
            best = r
            if best > 0.95:
                break
    return best, matched


def _char_overlap_ratio(a: str, b: str) -> float:
    """字符集合重叠率 (序列比对前的廉价预筛)。"""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(1, min(len(sa), len(sb)))


def _spoken_match_scores(text, anchor, raw_text):
    """Keep a directly negated fragment out of both fuzzy-match channels."""
    if not any(word in text for word in _PPT_NEGATIONS):
        return _match_scores(text, anchor)

    def negated(part):
        # Only a literal fragment of the anchor supplies evidence of a negated phrase.
        return any(b.size >= 2 and _negation_suffix(part[:b.a])
                   for b in SequenceMatcher(None, part, anchor).get_matching_blocks())

    if not negated(text):
        return _match_scores(text, anchor)

    best_score = best_cover = 0
    for clause in re.split(r'[。！？；，,.!?;\n]+', raw_text):
        part = _normalize(clause)
        # Final ASR often drops punctuation. A repeated keyword opening can start a
        # correction. Keep any preceding negation with the attempt that it modifies.
        cuts = [0]
        for occurrence in re.finditer(re.escape(anchor[:2]), part):
            start = occurrence.start()
            cut = start - len(_negation_suffix(part[:start]))
            if cut > cuts[-1]:
                cuts.append(cut)
        cuts.append(len(part))
        for begin, end in zip(cuts, cuts[1:]):
            attempt = part[begin:end]
            if attempt and not negated(attempt):
                score, cover = _match_scores(attempt, anchor)
                best_score = max(best_score, score)
                best_cover = max(best_cover, cover)
    return best_score, best_cover


class PresentationManager:
    """演示模式状态机与锚点匹配。PPT 执行由 ListenManager 调用 PPTManager 完成。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._active = False
        self._active_user = None   # 兼容保留(仅状态展示用), 匹配不区分说话人
        self._progress = -1        # 合并时间线指针，确认回翻后以实际页重锚
        self._timeline_revision = 0
        self._pres_speaker = None  # 最近命中段的归属角色 (仅展示)
        self._deck_page = None     # 全局进度 = PPT 实际页码 (跳页立即更新, 人工翻页经漂移确认后采纳)
        self._window = DEFAULT_FORWARD_WINDOW
        self._forward_only = True  # 语音只向前，确认的人工回退可以重新启用后续段
        self._max_step = 1         # 兼容保留: 前进窗口已把每次命中限制在前方 window 页内
        self._merged = []          # 合并时间线快照: 全部用户的段按页码排序
        self._last_matched = None   # 最近命中的锚点文本
        # --- 扩展状态 ---
        self._ppt_manager = None
        self._html_ppt_manager = None
        self._dry_run = False           # 排练评分: 匹配记分但不跳转
        self._voice_paused = False      # 导播屏暂停语音跟页
        self._manual_suppress_until = 0.0
        self._manual_reobserve_pending = False
        self._near_miss = None          # {position, anchor, page, click, score, ts}
        self._final_seq = 0             # 断句或打断连续判定的操作递增，流式字幕不计
        self._auto_confirm_from = None  # 可作为自动确认依据的提示 (时间线版本, 断句序号)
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
        self._reset_observation_tracking()

    def _reset_observation_tracking(self):
        self._deck_step = None
        self._waiting_for_step = False
        self._last_boot_epoch = None
        self._drift_ticks = 0
        self._drift_page = None
        self._last_obs_seq = None
        self._last_connection_epoch = None
        self._last_obs_backend = None
        self._last_obs_deck_id = None
        self._director_unreachable = False

    def _invalidate_timeline_locked(self):
        self._timeline_revision += 1
        self._final_seq += 1
        self._near_miss = self._auto_confirm_from = None
        self._last_matched = self._pres_speaker = None

    def on_director_generation(self, boot_epoch, generation):
        """Invalidate pending speech immediately. Only an observation may rewind progress."""
        with self._lock:
            key = (boot_epoch, generation)
            prior = getattr(self, '_director_generation', None)
            self._director_generation = key
            if prior is not None and prior != key:
                self._invalidate_timeline_locked()
                if prior[0] != boot_epoch:
                    self._reset_observation_tracking()
            self._last_boot_epoch = boot_epoch

    def sync_from_observation(self, obs: dict) -> bool:
        with self._lock:
            self._director_unreachable = bool(obs.get("director_unreachable"))
            if not self._record_observation_locked(obs):
                return False
            if self._active and not self._dry_run:
                self._adopt_page_locked(obs["page"], obs.get("step"))
            return True

    def _record_observation_locked(self, obs):
        if obs.get("director_unreachable") or not obs.get("connected"):
            return False
        page = obs.get("page")
        if type(page) is not int or page < 1:
            return False
        epoch, seq = obs.get("connection_epoch"), obs.get("obs_seq")
        if obs.get("boot_epoch") and self._last_boot_epoch and obs["boot_epoch"] != self._last_boot_epoch:
            return False
        if type(epoch) is int and type(self._last_connection_epoch) is int and epoch < self._last_connection_epoch:
            return False
        if ((epoch is not None and type(epoch) is not int)
                or (seq is not None and type(seq) is not int)):
            return False
        if epoch == self._last_connection_epoch:
            if seq is not None and self._last_obs_seq is not None and seq <= self._last_obs_seq:
                return False
            if (seq is None and obs.get("backend") == self._last_obs_backend
                    and obs.get("deck_id") == self._last_obs_deck_id):
                return False
        identity = (obs.get("backend"), obs.get("deck_id"))
        if ((self._last_obs_backend is not None or self._last_obs_deck_id is not None)
                and identity != (self._last_obs_backend, self._last_obs_deck_id)):
            self._invalidate_timeline_locked()
            self._deck_page = self._deck_step = None
            self._progress = -1
            self._waiting_for_step = False
        self._last_obs_seq, self._last_connection_epoch = seq, epoch
        self._last_obs_backend = obs.get("backend")
        self._last_obs_deck_id = obs.get("deck_id")
        return True

    def _remote_observation(self):
        router = getattr(self, '_presentation_router', None)
        if not getattr(router, 'is_remote', False):
            return False
        obs = router.get_status()
        self.sync_from_observation(obs)
        if obs.get("connected") and type(obs.get("page")) is int and obs["page"] >= 1:
            state = (obs["page"], obs.get("step") or 0)
            with self._lock:
                if self._rehearsing:
                    if self._rehearsal_last_state is not None and state != self._rehearsal_last_state:
                        self._rehearsal_events.append({"t": time.time(), "page": state[0], "click": state[1]})
                    self._rehearsal_last_state = state
        return True

    def set_managers(self, ppt_manager=None, html_ppt_manager=None):
        """注入执行层引用 (轮询实际页/步用); main.py 装配时调用一次。"""
        self._ppt_manager = ppt_manager
        self._html_ppt_manager = html_ppt_manager

    def _get_merged_cached(self):
        """匹配热路径取合并时间线: 流式增量 ~100ms 一次、逐句 pass-2 各一次,
        缓存免去每次 SQLite 查询; 保存脚本与开停演示时失效。"""
        with self._lock:
            if not self._merged:
                merged = storage.get_presentation_segments()
                merged.sort(key=lambda s: (int(s["page"]), int(s.get("click") or 0),
                                           s.get("username", ""), int(s.get("position", 0))))
                self._merged = merged
            return self._merged

    # --- 脚本管理 ---

    def get_script(self, username=None):
        """兼容保留: 返回合并时间线 (username 忽略)。"""
        return list(self._get_merged_cached())

    @staticmethod
    def _check_anchor_lengths(segments):
        """锚点过短(<4个有效字符)时子串匹配极易误触, 保存阶段直接拦截。"""
        for i, seg in enumerate(segments):
            anchor_n = _normalize(str(seg.get("anchor", "")))
            if len(anchor_n) < 4:
                return (f"第 {i + 1} 段锚点太短（归一化后仅 {len(anchor_n)} 字，"
                        f"至少 4 字，建议 6~12 字独有片段）")
        return None

    def save_script(self, segments, username=''):
        err = self._check_anchor_lengths(segments)
        if err:
            return False, err
        warnings = self._validate_script(segments)
        ok, msg = storage.save_presentation_segments(segments, username)
        if ok:
            with self._lock:
                self._merged = []
                self._timeline_revision += 1
                self._near_miss = None
                self._auto_confirm_from = None
        return ok, msg

    def save_script_bulk(self, segments):
        """全部视图批量保存: 每行带 username（角色，仅用于进度条归属展示），
        按用户分组整体重写。角色必须是已注册用户。"""
        err = self._check_anchor_lengths(segments)
        if err:
            return False, err
        if any(not str(s.get("username", "")).strip() for s in segments):
            return False, "存在未设置角色的段落，请在「角色」列为每行选择用户"
        unknown = sorted({str(s.get("username")).strip() for s in segments}
                         - set(storage.get_users()))
        if unknown:
            return False, f"角色未注册: {'、'.join(unknown)}（请先注册该用户或改选角色）"
        warnings = self._validate_script(segments)
        ok, msg = storage.save_presentation_segments_bulk(segments)
        if ok:
            with self._lock:
                self._merged = []
                self._timeline_revision += 1
                self._near_miss = None
                self._auto_confirm_from = None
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

    def _commit_hit_locked(self, idx, seg):
        """锁内提交一次锚点命中: 推进合并时间线指针与全局页码进度。
        返回带 position 的 seg 副本。"""
        self._progress = max(self._progress, idx)
        self._pres_speaker = seg.get("username") or self._pres_speaker
        self._last_matched = seg["anchor"]
        self._deck_page = int(seg["page"])  # 页码驱动: 命中即前进到锚点页
        self._deck_step = int(seg.get("click") or 0)
        out = dict(seg)
        out["position"] = idx
        self._near_miss = None  # 新命中覆盖旧的边际提示
        self._auto_confirm_from = None
        return out

    def start(self, username=None, position=None, window=None, forward_only=None,
              dry_run=None, max_step=None):
        """开启演示(总开关)。

        匹配只认关键词、不区分说话人 (username 仅作展示, 可传 None)。
        window: 前进窗口页数(默认沿用上次设置, 初始 2)——目标页须在当前
                实际页前方 0~window 页内; 0=不限页(仍只向前)。
        forward_only: 语音不触发回退。由实际页和动画步确认人工回退。
        dry_run: True=排练评分模式(匹配记分, 不实际跳转)。
        max_step: 兼容保留 (前进窗口已限制单次步幅)。
        """
        if not self._get_merged_cached():
            return False, "没有任何用户的台词脚本，请先为各讲者导入并保存"
        if position is None:
            position = 0
        with self._lock:
            # 配置项锁内更新: 避免并发 handle_text 读到半更新状态
            if window is not None:
                self._window = max(0, int(window))
            if forward_only is not None:
                self._forward_only = bool(forward_only)
            if dry_run is not None:
                self._dry_run = bool(dry_run)
            if max_step is not None:
                self._max_step = max(0, int(max_step))
            merged = self._merged
            self._active = True
            self._active_user = username or None
            self._progress = max(-1, min(int(position) - 1, len(merged) - 1))
            self._timeline_revision += 1
            self._pres_speaker = None
            self._reset_observation_tracking()
            self._deck_page = None      # 全局页码进度归零 (下方从实际页重新锚定)
            self._voice_paused = False
            self._near_miss = None
            self._auto_confirm_from = None
            self._manual_suppress_until = 0.0
            self._manual_reobserve_pending = False
            if self._dry_run:
                self._dry_run_stats = {"hits": {}, "near": {}, "scores": {},
                                       "suppressed": 0, "started_at": time.time()}
            else:
                self._dry_run_stats = None
        self._ensure_poller()
        # 以 PPT 实际页码锚定全局进度 (前进窗口的基准); 探测失败则等轮询采纳。
        # 同时把当前页前方的段立即标记跳过: 开演示时 PPT 已翻到中途,
        # 前面页的关键词从第一秒起就不再生效
        try:
            actual = None if self._remote_observation() else self._actual_state()
            if actual:
                with self._lock:
                    self._deck_page = int(actual[0])
                    self._deck_step = actual[1]
                    self._skip_segments_behind(int(actual[0]), self._deck_step)
                    if self._progress >= 0:
                        logger.info(f"[演示] 起始进度: 实际页 {actual[0]}, "
                                    f"前 {self._progress + 1} 段标记跳过")
        except Exception:
            pass
        mode = "排练评分(不跳转)" if self._dry_run else "正式"
        logger.info(f"Presentation mode started (keyword-only, {len(self._get_merged_cached())} 段), "
                    f"window={self._window}, dry_run={self._dry_run}, "
                    f"backend={getattr(getattr(self, '_presentation_router', None), 'selected_backend', None)}")
        return True, (f"演示总开关已开启（{mode}）：只认关键词不区分说话人，"
                      f"严格逐段推进（每次前进最多 {self._window} 页）"
                      "。演示模式期间常规页码绑定不参与跳页，IR 口令不受影响")

    def stop(self):
        with self._lock:
            self._reset_observation_tracking()
            self._active = False
            self._active_user = None
            self._progress = -1
            self._timeline_revision += 1
            self._pres_speaker = None
            self._deck_page = None
            self._merged = []
            self._voice_paused = False
            self._near_miss = None
            self._auto_confirm_from = None
            self._manual_suppress_until = 0.0
            self._manual_reobserve_pending = False
            self._dry_run_stats = None  # 统计随演示关闭; 报表应在关闭前经 dry_run_report 获取
        logger.info("Presentation mode stopped")
        return True, "演示模式已结束"

    def resync(self, position, username=None):
        """手动重同步: 指定合并时间线中当前应等待的段序号（从 1 开始;
        评委打断/跳讲后修复用）。username 参数兼容保留、不影响行为。"""
        merged = self._get_merged_cached()
        if not merged:
            return False, "台词脚本为空"
        position = max(0, min(int(position), len(merged) - 1))
        with self._lock:
            self._progress = position - 1
            self._timeline_revision += 1
            self._deck_page = int(merged[position]["page"])
            self._deck_step = None
            self._waiting_for_step = False
            self._near_miss = None
            self._auto_confirm_from = None
            self._manual_suppress_until = 0.0
            self._manual_reobserve_pending = False
        return True, (f"已重同步：等待第 {position + 1} 段"
                      f"「{merged[position]['anchor'][:12]}…」(第{merged[position]['page']}页)")

    def set_voice_paused(self, paused):
        """导播屏一键暂停/恢复语音跟页 (IR 等其他动作不受影响)。"""
        with self._lock:
            self._voice_paused = bool(paused)
            if paused:
                self._final_seq += 1
                self._auto_confirm_from = None
        return True, "语音跟页已暂停" if paused else "语音跟页已恢复"

    def can_commit_hit(self, idx: int, seg=None) -> bool:
        with self._lock:
            if seg is not None and (
                    seg.get("timeline_revision", self._timeline_revision) != self._timeline_revision
                    or (seg.get("auto_confirmed") and seg.get("confirmation_seq") != self._final_seq)
                    or not self._page_in_window(seg["page"], self._deck_page, self._window)):
                return False
            return (self._active and idx > self._progress and not self._voice_paused and not self._waiting_for_step
                    and (self._dry_run or time.monotonic() >= self._manual_suppress_until))

    def commit_hit(self, idx: int, seg: dict, *, observation=None) -> dict | None:
        with self._lock:
            if (not self._active or idx <= self._progress or self._waiting_for_step
                    or (seg.get("auto_confirmed") and seg.get("confirmation_seq") != self._final_seq)
                    or seg.get("timeline_revision", self._timeline_revision) != self._timeline_revision):
                return None
            if observation and observation.get("page") is not None:
                if observation["page"] != seg["page"] or (
                        observation.get("step") is not None and observation["step"] != int(seg.get("click") or 0)):
                    return None
                # 锚点回执的版本也进入高水位，迟到的旧观测不能触发错误回翻。
                revision = self._timeline_revision
                if not self._record_observation_locked(observation):
                    # Poller and receipt may carry the very same observation.
                    if (not observation.get("connected") or self._last_obs_seq is None
                            or observation.get("obs_seq") != self._last_obs_seq
                            or observation.get("connection_epoch") != self._last_connection_epoch
                            or self._deck_page != seg["page"]
                            or self._deck_step != observation.get("step")):
                        return None
                if self._timeline_revision != revision:
                    return None
            return dict(self._commit_hit_locked(idx, seg))

    def confirm_near_miss(self, commit: bool = True):
        """导播屏确认一次边际命中: 按已记录的等待段直接视为命中并跳转。
        超时(NEAR_MISS_TTL_S)或已被新命中覆盖后返回 None。"""
        with self._lock:
            nm = self._near_miss
            if not nm or time.time() - nm["ts"] > NEAR_MISS_TTL_S:
                return None
            pos = nm["position"]
            revision = self._timeline_revision
        merged = self._get_merged_cached()
        with self._lock:
            if (not self._active or pos <= self._progress or self._near_miss is not nm
                    or revision != self._timeline_revision or time.time() - nm["ts"] > NEAR_MISS_TTL_S):
                return None
            if not (0 <= pos < len(merged)):
                return None
            if (self._window > 0 and self._deck_page is not None
                    and int(merged[pos]["page"]) - self._deck_page > max(self._window, 3)):
                # 人工已翻远: 旧边际确认会把页码/进度带回旧页, 丢弃
                if commit:
                    self._near_miss = None
                return None
            seg = (self._commit_hit_locked(pos, merged[pos]) if commit
                   else dict(merged[pos], position=pos, timeline_revision=revision))
        logger.info(f"[演示] 边际命中人工确认: 段{pos + 1} "
                    f"「{seg['anchor'][:16]}…」score={nm['score']:.2f} "
                    f"-> 第{seg['page']}页第{seg.get('click', 0)}步")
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
        router = getattr(self, '_presentation_router', None)
        return router is not None and router.selected_backend == "html"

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
        router = getattr(self, '_presentation_router', None)
        selected_backend = router.selected_backend if router is not None else None
        with self._lock:
            progress = self._progress
            deck_page = self._deck_page
            deck_step = self._deck_step
            revision = self._timeline_revision
            waiting_for_step = self._waiting_for_step
            last_matched = self._last_matched
            speaker = self._pres_speaker
            near_miss = dict(self._near_miss) if self._near_miss else None
            if near_miss:
                near_miss["score"] = round(near_miss["score"], 3)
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
                "backend": selected_backend,
                "bridge_sticky": selected_backend == "html",
            }
        merged = self._get_merged_cached()
        waiting = progress + 1
        # 各角色进度条: 段的归属归属各 username, 已完成 = 合并序号 <= 进度指针
        totals, done = {}, {}
        for i, s in enumerate(merged):
            u = s.get("username", "")
            totals[u] = totals.get(u, 0) + 1
            if i <= progress:
                done[u] = done.get(u, 0) + 1
        users_progress = []
        for u, t in sorted(totals.items()):
            entry = {"username": u, "total": t, "done": done.get(u, 0)}
            nxt = next((s for i, s in enumerate(merged)
                        if i > progress and s.get("username", "") == u), None)
            if nxt is not None:
                entry["waiting_anchor"] = nxt["anchor"]
                entry["waiting_page"] = nxt["page"]
                entry["waiting_click"] = nxt.get("click", 0)
            users_progress.append(entry)
        bridge = None
        if self._html_ppt_manager is not None:
            bridge = self._html_ppt_manager.get_status()
        # 全局"下一个待说关键字": 合并时间线中进度之后的段里,
        # 优先页码严格大于当前实际页者 (当前页自己的未念段其切换任务已被
        # 人工翻页完成, 继续展示只会误导); 全部落后时不再回退旧词
        next_up = None
        pending = merged[waiting:]
        if pending:
            nxt = None
            if deck_page is not None:
                nxt = next((s for s in pending
                            if s["page"] > deck_page
                            or (s["page"] == deck_page and s.get("click", 0) > (deck_step or 0))), None)
                if nxt is None:
                    nxt = next((s for s in pending if s["page"] >= deck_page), None)
            if nxt is None and deck_page is None:
                nxt = pending[0]  # 进度未锚定: 按时间线序提示第一段
            if nxt is not None:
                next_up = {"anchor": nxt["anchor"], "username": nxt.get("username", ""),
                           "page": nxt["page"], "click": nxt.get("click", 0)}
        result = {
            "active": self._active,
            "user": self._active_user,
            "speaker": speaker,                      # 最近命中段的归属角色
            "window": self._window,
            "forward_only": self._forward_only,
            "max_step": self._max_step,
            "display_page": deck_page,
            "current_page": deck_page,
            "current_click": deck_step,
            "timeline_revision": revision,
            "waiting_for_step": waiting_for_step,
            "deck_page": deck_page,                  # 全局进度 = PPT 实际页码
            "next_up": next_up,                      # 下一个待说关键字 (+角色/页码)
            "total": len(merged),
            "waiting": waiting,                      # 正在等待的段序号(合并时间线)
            "waiting_anchor": merged[waiting]["anchor"] if 0 <= waiting < len(merged) else None,
            "waiting_target": ({"page": merged[waiting]["page"], "click": merged[waiting]["click"]}
                               if 0 <= waiting < len(merged) else None),
            "current": progress,                     # 已到达的段序号
            "current_target": ({"page": merged[progress]["page"], "click": merged[progress]["click"]}
                               if 0 <= progress < len(merged) else None),
            "last_matched": last_matched,
            "users": users_progress,
            "near_miss": near_miss,
            "rehearsal": rehearsal,
            "bridge": bridge,
        }
        result.update(extra)
        return result

    def manual_sync(self):
        """手动同步 (改完提示词后一键生效, 无需关闭再重开演示):
        重载脚本缓存 + 以 PPT 实际页码重导进度——当前页之前的段全部失效,
        当前页及之后的段全部复活 (含刚改过的关键词)。"""
        with self._lock:
            self._merged = []
            self._timeline_revision += 1
            self._near_miss = None
            self._auto_confirm_from = None
        merged = self._get_merged_cached()
        actual = None
        try:
            router = getattr(self, '_presentation_router', None)
            if getattr(router, 'is_remote', False):
                obs = router.get_status()
                self.sync_from_observation(obs)
                if obs.get("connected") and self._deck_page is not None:
                    actual = (self._deck_page, self._deck_step)
            else:
                actual = self._actual_state()
        except Exception:
            pass
        with self._lock:
            if actual:
                page = int(actual[0])
                self._deck_page = page
                self._deck_step = actual[1]
                # 以页码重导进度 (可前进也可回退): 当前页之前的段视为已跳过,
                # 其余全部复活——编辑后的新关键词立即按当前页规则可用
                self._progress = self._last_segment_before(page, self._deck_step)
            self._near_miss = None
            self._auto_confirm_from = None
            self._manual_suppress_until = 0.0
            self._manual_reobserve_pending = False
            self._drift_ticks = 0
            self._drift_page = None
        waiting = self._progress + 1
        waiting_txt = (f"等待第 {waiting} 段「{merged[waiting]['anchor'][:12]}…」"
                       if 0 <= waiting < len(merged) else "全部台词已在当前页之前")
        page_s = f"实际页 {self._deck_page}" if self._deck_page is not None else "页码未锚定(等轮询)"
        return True, f"已同步: 重载 {len(merged)} 段台词, {page_s}, {waiting_txt}"

    def on_manual_jump(self, page=None, suppress_s=2.5):
        """Adopt observed manual navigation; suppress voice while awaiting a report."""
        with self._lock:
            # 即使回读仍停在同一页，人工操作也打断先前的连续断句。
            self._final_seq += 1
            self._auto_confirm_from = None
            if page is None:
                self._manual_suppress_until = time.monotonic() + suppress_s
        observed = None
        if page is None:
            try:
                observed = self._actual_state(probe_com=True)
            except Exception:
                logger.debug("Manual page observation failed", exc_info=True)
        with self._lock:
            obs_page = int(observed[0]) if observed and observed[0] else None
            obs_step = observed[1] if observed else None
            if page is not None or (obs_page is not None and (obs_page != self._deck_page or
                    (self._deck_step is not None and obs_step is not None and obs_step != self._deck_step))):
                page = int(page) if page is not None else obs_page
                self._adopt_page_locked(page, obs_step)
                self._manual_suppress_until = 0.0
                self._manual_reobserve_pending = False
            else:
                self._manual_suppress_until = time.monotonic() + suppress_s
                self._manual_reobserve_pending = True
            self._drift_ticks = 0
            self._drift_page = None

    def _skip_segments_behind(self, page, step=None):
        """人工翻到 page 页后, 页码 < page 的未命中段视为已被跳过:
        合并时间线指针推进到其中最后一个 (待讲提示/进度条不再等待旧词)。
        调用方需持有 self._lock。"""
        last = self._last_segment_before(page, step)
        if last > self._progress:
            logger.info(f"[演示] 翻页跳过第 {self._progress + 2}~{last + 1} 段 (实际页已到 {page})")
            self._progress = last

    def _last_segment_before(self, page, step=None, *, inclusive=False):
        merged = self._get_merged_cached()
        last = -1
        for i, s in enumerate(merged):
            position = (int(s["page"]), int(s.get("click") or 0))
            if position < (page, step or 0) or (inclusive and position == (page, step)):
                last = i
            else:
                break
        return last

    def _adopt_page_locked(self, page, step=None):
        previous = self._deck_page
        previous_step = self._deck_step
        step = step if type(step) is int and step >= 0 else None
        if step is None and previous is not None and (
                page < previous or (page == previous and (previous_step or 0) > 0)):
            if not self._waiting_for_step:
                self._invalidate_timeline_locked()
            self._waiting_for_step = True
            return
        self._waiting_for_step = False
        self._deck_page, self._deck_step = page, step
        moved = page != previous or (previous_step is not None and step != previous_step)
        if moved:
            self._final_seq += 1
            self._auto_confirm_from = None
        if self._manual_reobserve_pending and moved:
            self._manual_reobserve_pending = False
            self._manual_suppress_until = 0.0
        if previous is not None and step is not None and (page, step) < (previous, previous_step or 0):
            self._progress = self._last_segment_before(page, step, inclusive=True)
            self._invalidate_timeline_locked()
            logger.info("[演示] 确认回到第%d页第%d步，重新等待此位置之后的锚点", page, step)
        else:
            self._skip_segments_behind(page, step)

    # --- 后台轮询: 翻页事件捕获 + 物理翻页漂移对齐 ---

    def _ensure_poller(self):
        if self._poll_thread is None or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="pres-poller", daemon=True)
            self._poll_thread.start()

    def _actual_state(self, probe_com=True):
        """Read only the selected backend; disconnected HTML never probes COM."""
        router = getattr(self, '_presentation_router', None)
        if router is None:
            return None
        st = router.get_status(probe_native=probe_com)
        if st.get('running') and st.get('current_slide'):
            try:
                step = st.get('click_index')
                return int(st['current_slide']), step if type(step) is int and step >= 0 else None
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
        COM 探测每 2 tick(1s) 一次 (实例线程缓存后单次仅毫秒级):
        翻页笔/鼠标在放映中翻页后, 进度最迟 ~1s 同步到新页。"""
        if not (self._active or self._rehearsing):
            return
        if self._remote_observation():
            return
        self._poll_tick = getattr(self, "_poll_tick", 0) + 1
        state = self._actual_state(probe_com=(self._poll_tick % 2 == 1))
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
            # 漂移对齐 + 全局页码进度: 实际页与进度不一致, 连续
            # DRIFT_CONFIRM_TICKS 次一致才采纳为新的全局进度 (两次确认
            # 过滤"语音刚跳转、实际页还没更新"的瞬态)
            if self._active and not self._dry_run:
                ref = self._deck_page
                if (page, step) != (ref, self._deck_step) or self._waiting_for_step:
                    if getattr(self, "_drift_page", None) == (page, step):
                        self._drift_ticks = getattr(self, "_drift_ticks", 0) + 1
                    else:
                        self._drift_page = (page, step)
                        self._drift_ticks = 1
                    if self._manual_reobserve_pending or self._drift_ticks >= DRIFT_CONFIRM_TICKS:
                        self._manual_reobserve_pending = False
                        self._manual_suppress_until = 0.0
                        logger.info(f"[演示] 实际页 第{page}页 与进度 "
                                    f"{ref if ref is not None else '未锚定'} 不一致, "
                                    f"采纳为全局页码进度")
                        self._adopt_page_locked(page, step)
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

    @staticmethod
    def _page_in_window(page, deck, window):
        return deck is None or (int(page) >= deck and (window == 0 or int(page) - deck <= window))

    def handle_live_text(self, live_text: str, username: str = None, commit: bool = True):
        """流式字幕的锚点先行命中 (2pass pass-1): 关键词完整出现在当前句
        增量文本中即视为该段已念到, 立即跳转 —— 不等断句/SenseVoice/声纹。

        - 只认关键词、不区分说话人 (username 仅兼容签名);
        - 包含式判定 (子串 = 命中), 不做模糊分: 半句文本的相似度不可靠;
        - 严格逐段推进: 已用过的段不复燃; 目标页须在当前实际页前方
          0~window 页 (window=0 不限页仍只向前)。

        Returns: 命中段 dict (含 position, live=True) 或 None。
        """
        with self._lock:
            if not self._active or self._voice_paused or self._dry_run or self._waiting_for_step:
                return None
            if not self._dry_run and time.monotonic() < self._manual_suppress_until:
                return None
            window = self._window
            deck = self._deck_page
            progress = self._progress
            revision = self._timeline_revision

        segs = self._get_merged_cached()
        text_n = _normalize(live_text)
        if not text_n or not segs:
            return None
        for idx, seg in enumerate(segs):
            anchor_n = _normalize(seg["anchor"])
            if not anchor_n or not _contains_anchor(text_n, anchor_n):
                continue
            # 严格逐段推进: 已用过的段不复燃; 页码只向前、最多前方 window 页
            if idx <= progress:
                continue
            if not self._page_in_window(seg["page"], deck, window):
                continue
            with self._lock:
                if (not self._active or self._voice_paused or self._dry_run
                        or idx <= self._progress or revision != self._timeline_revision
                        or time.monotonic() < self._manual_suppress_until
                        or not self._page_in_window(seg["page"], self._deck_page, self._window)):
                    return None
                seg_hit = (self._commit_hit_locked(idx, seg) if commit
                           else dict(seg, position=idx, timeline_revision=revision))
            seg_hit["live"] = True
            logger.info(f"[演示] 流式锚点先行命中 段{idx + 1}/{len(segs)} "
                        f"「{seg['anchor'][:16]}…」-> 第{seg_hit['page']}页 "
                        f"第{seg_hit.get('click', 0)}步")
            return seg_hit
        return None

    def handle_text(self, text: str, username: str = None, commit: bool = True):
        """全段扫描匹配: 每段按自己的阈值判断, 取最高分命中。

        - 只认关键词、不区分说话人 (username 仅兼容签名);
        - 子串命中 = 满分 1.0；跨过一页或更多页时须完整命中。
        - 当前待翻下一页的四字词可用单字同音命中。拼音相近仅提示人工确认；
          其他短词要求子串命中，长词用 SequenceMatcher 相似度。
        - **统一字数预算**: 阈值 T 直接控制 可错字数 = 可漏字数 =
          floor(锚点字数 × (1−T))。错字通道看相似度, 漏字通道看按顺序覆盖
          字数, 共用同一预算, 任一在预算内即命中 (漏字通道仅 ≥6 字锚点启用
          ——短锚点漏一字即面目全非)。漏字通道只在断句后的 pass-2 生效:
          流式半句文本的覆盖虚高, 先行通道保持子串严格判定;
        - 严格逐段推进: 已用过的段不复燃; 目标页须在当前实际页前方
          0~window 页 (window=0 不限页仍只向前);
        - dry_run 模式: 照常命中/记分, 返回段带 dry_run 标志由调用方抑制跳转

        Returns:
            (matched: bool, segment: dict|None)  segment 含 anchor/page/click/position
        """
        text_n = _normalize(text)
        if not text_n:
            return False, None
        with self._lock:
            if not self._active:
                return False, None
            if self._voice_paused or self._waiting_for_step:
                return False, None  # 导播屏暂停语音跟页
            if not self._dry_run and time.monotonic() < self._manual_suppress_until:
                return False, None
            window = self._window
            deck = self._deck_page
            waiting_idx = self._progress + 1
            revision = self._timeline_revision
            self._final_seq += 1
            final_seq = self._final_seq

        segs = self._get_merged_cached()
        if not segs:
            return False, None

        best = None  # (score, seg_with_pos)
        scored = {}  # position -> 本次得分 (边际命中判定用)
        short_near = False
        blocked_match = None
        for idx, seg in enumerate(segs):
            if idx < waiting_idx:
                continue  # 严格逐段推进: 已用过的段不复燃
            seg_page = int(seg["page"])
            anchor_n = _normalize(seg["anchor"])
            if not anchor_n:
                continue
            exact = anchor_n in text_n
            if exact and not _contains_anchor(text_n, anchor_n):
                if len(anchor_n) <= SUBSTRING_ONLY_MAX_LEN:
                    continue
                exact = False  # A later affirmative correction may still match the long anchor.
            if not self._page_in_window(seg_page, deck, window):
                if exact and deck is not None and seg_page > deck and blocked_match is None:
                    blocked_match = (idx, seg_page)
                continue
            # 漏一页后的接续需要完整锚点，确认前不让低分文本跨页。
            if deck is not None and seg_page - deck > 1 and not exact:
                continue
            threshold = float(seg.get("threshold", DEFAULT_THRESHOLD))
            homophone = False
            if len(anchor_n) <= SUBSTRING_ONLY_MAX_LEN:
                if (not exact and len(anchor_n) == 4 and idx == waiting_idx
                        and deck is not None and seg_page == deck + 1
                        and all('一' <= char <= '龥' for char in anchor_n)):
                    homophone, short_near = _short_anchor_match(text_n, anchor_n)
                score = 1.0 if exact else 0.95 if homophone else 0.0
                matched = len(anchor_n) if exact or homophone else 0
            else:
                score, matched = (1.0, len(anchor_n)) if exact else _spoken_match_scores(text_n, anchor_n, text)
            # 统一字数预算: 可错字数 = 可漏字数 = floor(锚点字数 × (1 - 阈值))。
            # 错字通道看相似度, 漏字通道看按顺序覆盖字数, 共用同一预算 K,
            # 任一通道在预算内即命中 (漏字通道仅长锚点启用, 防短锚误触)
            omit_hit = False
            passed = homophone or score >= threshold
            la = len(anchor_n)
            budget = int(la * (1.0 - threshold))
            if (not passed and la >= OMIT_MIN_ANCHOR_LEN
                    and (la - matched) <= budget):
                passed = True
                omit_hit = True
                score = max(score, matched / la)  # 仅作排序分兜底
            scored[idx] = score
            if passed and (best is None or score > best[0]):
                seg_hit = dict(seg)
                seg_hit["position"] = idx
                if homophone:
                    seg_hit["homophone"] = True
                if omit_hit:
                    seg_hit["omit_hit"] = True
                    seg_hit["omit_cover"] = round(matched / la, 3)
                best = (score, seg_hit)

        if best is None:
            if blocked_match is None and waiting_idx in scored:
                wseg = segs[waiting_idx]
                wth = float(wseg.get("threshold", DEFAULT_THRESHOLD))
                wscore = scored[waiting_idx]
                if short_near or wth - NEAR_MISS_BAND <= wscore < wth:
                    with self._lock:
                        if (not self._active or self._voice_paused or revision != self._timeline_revision
                                or final_seq != self._final_seq or waiting_idx != self._progress + 1
                                or deck != self._deck_page or window != self._window
                                or (not self._dry_run and time.monotonic() < self._manual_suppress_until)):
                            return False, None
                        previous = self._near_miss
                        now = time.time()
                        if (not short_near and self._auto_confirm_from == (revision, final_seq - 1)
                                and previous and previous["position"] == waiting_idx
                                and 0 <= now - previous["ts"] <= NEAR_MISS_TTL_S
                                and wscore >= previous["score"]):
                            best = (wth, dict(wseg, position=waiting_idx, auto_confirmed=True,
                                             confirmation_seq=final_seq))
                        self._near_miss = {
                            "position": waiting_idx, "anchor": wseg["anchor"],
                            "page": int(wseg["page"]), "click": int(wseg.get("click", 0)),
                            "score": 0.75 if short_near else wscore, "ts": now,
                        }
                        self._auto_confirm_from = None if short_near else (revision, final_seq)
                        stats = self._dry_run_stats
                        if stats is not None and best is None:
                            stats["near"][waiting_idx] = stats["near"].get(waiting_idx, 0) + 1
                    if short_near:
                        logger.info("[演示] 待翻第%d页「%s」有近音转写，等待人工确认或完整关键词",
                                    wseg["page"], wseg["anchor"])
            if best is None:
                if blocked_match:
                    logger.info("[演示] 锚点完整出现但目标页超出窗口: 段%d 第%d页，当前第%d页，窗口%d页",
                                blocked_match[0] + 1, blocked_match[1], deck, window)
                return False, None

        score, seg = best
        with self._lock:
            if (not self._active or self._voice_paused or revision != self._timeline_revision
                    or seg["position"] <= self._progress
                    or (seg.get("auto_confirmed") and final_seq != self._final_seq)
                    or (not self._dry_run and time.monotonic() < self._manual_suppress_until)
                    or not self._page_in_window(seg["page"], self._deck_page, self._window)):
                return False, None
            if self._dry_run or commit:
                seg = self._commit_hit_locked(seg["position"], seg)
            else:
                seg["timeline_revision"] = revision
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
                    f"{' (排练不跳转)' if seg.get('dry_run') else ''}"
                    f"{' (同音命中)' if seg.get('homophone') else ''}"
                    f"{' (漏字命中: 覆盖' + str(seg.get('omit_cover')) + ')' if seg.get('omit_hit') else ''}")
        return True, seg
