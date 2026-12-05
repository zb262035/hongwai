#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""PPT 控制纯文本逻辑离线测试 (不加载模型, 不需要 PPT/COM/桥在线)。

覆盖: 锚点区分度优选 / handle_text 匹配语义 / handle_live_text 流式先行 /
near_miss 连续自动确认 / match_ppt_prompt 常规绑定。
"""
from _bootstrap import ensure_project_root
ensure_project_root()

print("=== PPT 逻辑离线测试 ===\n")

from app.managers.presentation_manager import PresentationManager, NEAR_MISS_BAND
from app.managers.ppt_manager import PPTManager


def make_pres(segments, active_user=None, window=2, forward_only=True):
    """直接构造运行态 (绕过 start(): 避免拉起轮询线程)。"""
    p = PresentationManager()
    p._active = True
    p._active_user = active_user
    p._merged = [dict(s) for s in segments]  # isolate from runtime SQLite
    p._deck_page = None
    p._window = window
    p._forward_only = forward_only
    return p


# ── 1. _pick_anchor: 区分度优选 ──────────────────────────────
pm = PresentationManager()
anchor = pm._pick_anchor("今天我们给大家介绍手语翻译系统的整体架构设计",
                         ["手语翻译系统的训练过程比较复杂",
                          "最后是项目的落地和商业化进展"])
assert anchor and all(c in "今天我们给大家介绍手语翻译系统的整体架构设计" for c in anchor)
# 选出的锚点应与其余段相似度低 (区分度高)
from app.managers.presentation_manager import _match_score, _normalize
others = ["手语翻译系统的训练过程比较复杂", "最后是项目的落地和商业化进展"]
worst = max(_match_score(_normalize(o), anchor) for o in others)
assert worst <= 0.5, f"锚点区分度不足: worst={worst}"
print(f"[1] _pick_anchor: 「{anchor}」worst_sim={worst:.2f} OK")

# ── 2. handle_text: 匹配语义 ─────────────────────────────────
segs = [
    {"anchor": "整体架构设计", "page": 2, "click": 0, "threshold": 0.65},
    {"anchor": "训练过程复杂", "page": 3, "click": 1, "threshold": 0.65},
    {"anchor": "商业化", "page": 5, "click": 0, "threshold": 0.65},
]
p = make_pres(segs)
ok, seg = p.handle_text("首先看整体架构设计这一部分", username=None)
assert ok and seg["page"] == 2 and seg["position"] == 0
# 进度锚定后 forward_only: 目标必须严格在前方
ok2, seg2 = p.handle_text("我们再回到整体架构设计", username=None)
assert not ok2, "forward_only 应拒绝回退"
ok3, seg3 = p.handle_text("接下来训练过程比较复杂的内容", username=None)
assert ok3 and seg3["page"] == 3 and seg3["click"] == 1
# 短锚点只认子串
p2 = make_pres([{"anchor": "落地", "page": 7, "click": 0, "threshold": 0.65}])
ok4, seg4 = p2.handle_text("最终我们考虑怎么让它落地", username=None)
assert ok4 and seg4["page"] == 7
ok5, _ = p2.handle_text("这块土地地面很硬", username=None)
assert not ok5, "短锚点只认子串, 不应模糊命中"
print("[2] handle_text: 子串/forward_only/短锚点 OK")

# ── 3. handle_live_text: 流式先行 ────────────────────────────
p3 = make_pres(segs)
seg = p3.handle_live_text("下面我们来看整体架构设", username=None)
assert seg is None, "锚点未完整出现不应命中"
seg = p3.handle_live_text("下面我们来看整体架构设计的部分", username=None)
assert seg is not None and seg["page"] == 2 and seg.get("live")
assert p3._deck_page == 2  # 状态已推进, pass-2 重复匹配被 forward_only 吸收
seg = p3.handle_live_text("再看整体架构设计", username=None)
assert seg is None, "forward_only 同样约束流式先行"
# 当前版本：角色只展示，不作为关键词跟页授权
p4 = make_pres(segs, active_user="全栈")
assert p4.handle_live_text("现在讲整体架构设计", username="模型") is not None
assert p4.handle_live_text("现在讲整体架构设计", username="全栈") is None  # 同一关键词不得复燃
# dry_run 不先行
p5 = make_pres(segs); p5._dry_run = True
assert p5.handle_live_text("现在讲整体架构设计", username=None) is None
print("[3] handle_live_text: 包含式/进度/跨角色关键词/去重/dry_run OK")

# ── 4. near_miss 连续两次且不降 → 自动确认 ───────────────────
# 边际提示按当前合并时间线的等待段判断。
# 构造: 锚点7字, 两次文本各错一个尾字 → 相似度 0.857 ∈ [0.80, 0.90)
p6 = make_pres([{"anchor": "商业化进展顺利", "page": 8, "click": 0, "threshold": 0.90}],
               active_user="全栈")
ok, _ = p6.handle_text("商业化进展顺了", username="全栈")
assert not ok and p6._near_miss is not None, f"ok={ok} nm={p6._near_miss}"
ok, seg = p6.handle_text("商业化进展顺吗", username="全栈")
assert ok and seg.get("auto_confirmed") and seg["page"] == 8, f"auto={seg}"
# 分数掉出边际带 → 不自动确认 (等待 pass-2 或人工)
p6b = make_pres([{"anchor": "商业化进展顺利", "page": 8, "click": 0, "threshold": 0.90}],
                active_user="全栈")
p6b.handle_text("商业化进展顺了", username="全栈")   # 0.857 入带
ok, _ = p6b.handle_text("商业化的情况有变化", username="全栈")  # 分数掉出带外
assert not ok, "带外分数不应自动确认"
print("[4] near_miss 自动确认 OK")

# ── 5. match_ppt_prompt: 常规绑定 ────────────────────────────
ppt = PPTManager()
from unittest.mock import patch
from app.managers.ppt_manager import invalidate_ppt_binding_cache
invalidate_ppt_binding_cache()
with patch('app.managers.ppt_manager.storage.get_ppt_bindings', return_value=[{"prompt": "下一页", "page": 3, "click": 0},
                               {"prompt": "看架构图", "page": 5, "click": 2}]):
    pr, pg, ck = ppt.match_ppt_prompt("全栈", "请看下一页")
    assert (pr, pg, ck) == ("下一页", 3, 0)
    pr, pg, ck = ppt.match_ppt_prompt("全栈", "看下架构的图")  # 模糊 0.89 ≥ 0.8
    assert pr == "看架构图" and pg == 5 and ck == 2
    pr, pg, ck = ppt.match_ppt_prompt("全栈", "看下架构的图形设计")  # 模糊 < 0.8
    assert pr is None, "低于阈值不应命中"
    pr, _, _ = ppt.match_ppt_prompt("全栈", "别下一页")  # 紧邻否定词被守卫拦截
    assert pr is None
    pr, _, _ = ppt.match_ppt_prompt("全栈", "完全无关的一句话内容")
    assert pr is None
invalidate_ppt_binding_cache()
print("[5] match_ppt_prompt: 精确/包含/否定/无关 OK")

print("\nALL OK")
