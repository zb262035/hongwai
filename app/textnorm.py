"""提示词/锚点文本归一化与否定防护 —— 全系统唯一实现。

listen_manager(提示词匹配、救回) 与 ppt_manager(PPT绑定匹配) 共用;
此前三处各持一份正则与否定词表, 拼音匹配新增时就因其中一份缺否定
防护差点造成误发射 —— 复制的风险已兑现过, 收敛于此。
"""
import re

# 只保留中日韩文字/字母/数字 (拼音路在 listen_manager 内另行处理)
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
