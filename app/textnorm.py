"""提示词/锚点文本归一化与否定防护 —— 全系统唯一实现。

listen_manager(提示词匹配、救回) 与 ppt_manager(PPT绑定匹配) 共用;
此前三处各持一份正则与否定词表, 拼音匹配新增时就因其中一份缺否定
防护差点造成误发射 —— 复制的风险已兑现过, 收敛于此。
"""
import logging
import re

logger = logging.getLogger(__name__)

# 只保留中日韩文字/字母/数字
NORMALIZE_RE = re.compile(r'[^一-龥a-zA-Z0-9]')

# 指令前的否定词: 命中则跳过该提示词 ("别开空调"不得触发"开空调")
NEG_SINGLE = ('别', '不', '勿', '莫', '没')
NEG_DOUBLE = ('不要', '不用', '没法', '无法')


def normalize(text) -> str:
    return NORMALIZE_RE.sub('', text or '').lower()


def negation_before(prefix: str) -> bool:
    """提示词命中位置紧前的文本是否含否定词 (前缀为命中点之前的部分)。"""
    last1 = prefix[-1] if prefix else ''
    last2 = prefix[-2:] if len(prefix) >= 2 else ''
    return last1 in NEG_SINGLE or last2 in NEG_DOUBLE


# --- 拼音模糊匹配辅助 (A2) ---
# 中文 ASR 错误以同音字为主: "大屏幕"→"大凭慕" 字面指标掉到 0.5, 拼音序列不变。
# pypinyin 未安装时自动退回纯字面匹配, 不报错。
_PINYIN_UNAVAILABLE = object()
_lazy_pinyin = None


def to_pinyin(text_n):
    """归一化文本 -> 无声调拼音串（空格分隔音节, 防 xian/xi'an 粘连误判）。"""
    global _lazy_pinyin
    if not text_n or _lazy_pinyin is _PINYIN_UNAVAILABLE:
        return ''
    if _lazy_pinyin is None:
        try:
            from pypinyin import lazy_pinyin
            _lazy_pinyin = lazy_pinyin
        except ImportError:
            _lazy_pinyin = _PINYIN_UNAVAILABLE
            logger.warning("pypinyin not installed, pinyin fuzzy matching disabled")
            return ''
    try:
        return ' '.join(_lazy_pinyin(text_n, errors='ignore'))
    except Exception:
        return ''
