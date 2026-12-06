"""sherpa-onnx KWS hotword side-track for the server listen loop.

Streams the mic audio through sherpa-onnx's KeywordSpotter (streaming
zipformer zh-14M, ~20MB int8, CPU RTF ~0.01) so bound prompts like
「请看大屏幕」 are detected mid-speech — independent of VAD segmentation
and the ASR pipeline. On a hit, ListenManager fires the prompt through the
same debounce + serial chain as the normal path.

The keywords file is regenerated from the bound prompts at every listen
start (one space-separated CJK-char token per char + a global boost score;
this model's tokens are plain hanzi, no pinyin mapping needed).
"""
import logging
import os
import threading

import numpy as np

from app.config import (
    KWS_MODEL_DIR, KWS_KEYWORDS_FILE, KWS_KEYWORDS_SCORE,
    KWS_KEYWORDS_THRESHOLD, TARGET_SAMPLE_RATE, SHERPA_PROVIDER,
)

logger = logging.getLogger(__name__)


class KwsStream:
    """One KWS session over the server mic audio.

    load(prompt_texts) writes the keywords file and builds the spotter;
    feed(chunk) returns the prompt texts whose keyword fired in it.
    """

    # 模块级单例缓存: (绑定提示词集合) -> (spotter, keyword_map)。
    # spotter 与 keywords 文件绑定, 提示词没变就无需重建 (省 0.5~2s 重建)。
    _spotter_cache: dict = {}

    def __init__(self):
        self._spotter = None
        self._stream = None
        self._lock = threading.Lock()
        self._keyword_map = {}  # normalized keyword tokens -> original prompt

    @staticmethod
    def available():
        return (os.path.isdir(KWS_MODEL_DIR)
                and os.path.isfile(os.path.join(KWS_MODEL_DIR, 'tokens.txt')))

    def load(self, prompt_texts):
        """Build the keywords file from bound prompts and init the spotter.
        Prompts containing out-of-vocab chars are skipped (logged)."""
        prompt_texts = [p for p in {t.strip() for t in prompt_texts} if p]
        if not prompt_texts:
            raise ValueError('no prompts bound, KWS disabled')

        tokens_path = os.path.join(KWS_MODEL_DIR, 'tokens.txt')
        with open(tokens_path, encoding='utf-8') as f:
            vocab = {line.split()[0] for line in f if line.strip()}

        lines, skipped = [], []
        for prompt in prompt_texts:
            chars = [c for c in prompt if not c.isspace()]
            if all(c in vocab for c in chars):
                lines.append(' '.join(chars))
            else:
                skipped.append(prompt)
        if not lines:
            raise ValueError(f'no prompt fully in vocab, KWS disabled (skipped: {skipped})')
        if skipped:
            logger.info(f'KWS skipped out-of-vocab prompts: {skipped}')

        os.makedirs(os.path.dirname(KWS_KEYWORDS_FILE) or '.', exist_ok=True)
        with open(KWS_KEYWORDS_FILE, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')

        cache_key = frozenset(lines)
        cached = KwsStream._spotter_cache.get(cache_key)
        if cached is not None:
            self._spotter, self._keyword_map = cached
        else:
            import sherpa_onnx
            self._spotter = sherpa_onnx.KeywordSpotter(
                tokens=tokens_path,
                encoder=os.path.join(KWS_MODEL_DIR, 'encoder-epoch-99-avg-1.int8.onnx'),
                decoder=os.path.join(KWS_MODEL_DIR, 'decoder-epoch-99-avg-1.onnx'),
                joiner=os.path.join(KWS_MODEL_DIR, 'joiner-epoch-99-avg-1.int8.onnx'),
                keywords_file=KWS_KEYWORDS_FILE,
                num_threads=2, sample_rate=TARGET_SAMPLE_RATE, feature_dim=80,
                keywords_score=KWS_KEYWORDS_SCORE,
                keywords_threshold=KWS_KEYWORDS_THRESHOLD,
                provider=SHERPA_PROVIDER,
            )
            # 检出返回的是去空格后的 token 串, 可能与提示词有轻微出入 (首字偶尔被
            # 吞), 记录映射: 关键词串/提示词互相包含即可归位到原提示词。
            self._keyword_map = {}
            for line in lines:
                norm = line.replace(' ', '')
                self._keyword_map[norm] = norm
                for p in prompt_texts:
                    if norm in p.replace(' ', '') or p.replace(' ', '') in norm:
                        self._keyword_map[norm] = p
            KwsStream._spotter_cache = {cache_key: (self._spotter, self._keyword_map)}
        # 每次监听会话用全新 stream, 不带入上一会话的解码状态
        self._stream = self._spotter.create_stream()

    @property
    def chunk_samples(self):
        return 1600  # 100ms — KWS 喂入粒度

    def feed(self, chunk):
        """Feed one 16k mono float32 chunk; return list of matched prompts."""
        with self._lock:
            self._stream.accept_waveform(TARGET_SAMPLE_RATE, chunk)
            while self._spotter.is_ready(self._stream):
                self._spotter.decode_stream(self._stream)
            kw = (self._spotter.get_result(self._stream) or '').strip().replace(' ', '')
            if not kw:
                return []
            self._spotter.reset_stream(self._stream)
        matched = self._keyword_map.get(kw)
        if matched is None:  # 部分命中: 找互相包含的关键词
            for norm, prompt in self._keyword_map.items():
                if norm in kw or kw in norm:
                    matched = prompt
                    break
        return [matched] if matched else []
