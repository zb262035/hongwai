"""sherpa-onnx streaming Paraformer live-caption side-track (2pass pass-1).

Feeds the mic audio through the streaming Paraformer (CPU int8 ONNX) so the
live transcript grows while the speaker is still talking. This is pass 1 of
the 2pass design: pass 2 (SenseVoice per-VAD-segment) stays authoritative for
final text and speaker binding. Deliberately NOT used for command firing —
KWS (app/kws_sherpa.py) owns that path.
"""
import glob
import logging
import os
import threading

import numpy as np

from app.config import PARA_STREAM_MODEL_DIR, TARGET_SAMPLE_RATE, SHERPA_PROVIDER

logger = logging.getLogger(__name__)


class ParaformerStream:
    """One live-caption session over the server mic audio.

    feed(chunk) decodes incrementally and returns only the NEW text (diffed
    against the previous result) — concatenate the deltas to get the full
    running transcript of the session.
    """

    _recognizer_cache = None  # 模块级单例: 识别器无会话状态, 每次监听只建新 stream

    def __init__(self):
        self._recognizer = None
        self._stream = None
        self._lock = threading.Lock()
        self._prev_text = ''

    @staticmethod
    def available():
        return (os.path.isdir(PARA_STREAM_MODEL_DIR)
                and os.path.isfile(os.path.join(PARA_STREAM_MODEL_DIR, 'tokens.txt')))

    @staticmethod
    def _pick(needle):
        """prefer int8 variant, fall back to fp32"""
        hits = sorted(glob.glob(os.path.join(PARA_STREAM_MODEL_DIR, f'*{needle}*.onnx')))
        int8 = [h for h in hits if 'int8' in os.path.basename(h)]
        return (int8 or hits)[0] if hits else None

    def load(self):
        if ParaformerStream._recognizer_cache is not None:
            # 复用已加载的识别器, 免去每次开关监听重新读盘初始化 (0.5~2s)
            self._recognizer = ParaformerStream._recognizer_cache
        else:
            import sherpa_onnx
            encoder = self._pick('encoder')
            decoder = self._pick('decoder')
            if not (encoder and decoder):
                raise FileNotFoundError(f'paraformer onnx missing in {PARA_STREAM_MODEL_DIR}')
            self._recognizer = sherpa_onnx.OnlineRecognizer.from_paraformer(
                tokens=os.path.join(PARA_STREAM_MODEL_DIR, 'tokens.txt'),
                encoder=encoder, decoder=decoder,
                num_threads=2, sample_rate=TARGET_SAMPLE_RATE, feature_dim=80,
                enable_endpoint_detection=False, provider=SHERPA_PROVIDER,
            )
            ParaformerStream._recognizer_cache = self._recognizer
        # 每次监听会话用全新 stream + 清空增量基线, 不带入上一会话状态
        self._stream = self._recognizer.create_stream()
        self._prev_text = ''

    def feed(self, chunk):
        """Feed one 16k mono float32 chunk; return newly confirmed text ('' if none)."""
        with self._lock:
            self._stream.accept_waveform(TARGET_SAMPLE_RATE, chunk)
            while self._recognizer.is_ready(self._stream):
                self._recognizer.decode_stream(self._stream)
            full = self._recognizer.get_result(self._stream) or ''
        if not full or full == self._prev_text:
            return ''
        # 公共前缀 diff: 流式 paraformer 单调增长, 但防回退时重复输出
        n = min(len(self._prev_text), len(full))
        i = 0
        while i < n and self._prev_text[i] == full[i]:
            i += 1
        delta = full[i:]
        self._prev_text = full
        return delta
