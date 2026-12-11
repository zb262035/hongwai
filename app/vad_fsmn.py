"""Streaming FSMN-VAD sentence endpointing for the server listen loop.

FSMN-VAD (FunASR, iic/speech_fsmn_vad_zh-cn-16k-common-pytorch, ~1.7MB) is
the segmentation model Alibaba's pipeline pairs with SenseVoice: fed 200ms
chunks it emits sentence start/end events frame-accurately, replacing the
hand-tuned energy+Silero two-stage endpointing. When models/fsmn-vad is
missing or funasr fails, ListenManager falls back to the legacy loop.
"""
import logging
import threading

import numpy as np

from app.config import (
    FSMN_VAD_MODEL_DIR, FSMN_VAD_CHUNK_MS, FSMN_VAD_END_SILENCE_MS,
    TARGET_SAMPLE_RATE,
)

logger = logging.getLogger(__name__)

EVENT_START = 'start'
EVENT_END = 'end'

# Stream instances share one loaded model; each keeps its own cache/state so a
# listen start/stop cycle never carries VAD state across sessions.
_shared_model = None
_shared_lock = threading.Lock()


def _get_model():
    global _shared_model
    with _shared_lock:
        if _shared_model is None:
            from funasr import AutoModel
            # FunASR defaults to CUDA and empties the PyTorch CUDA cache after
            # every GPU inference. Keep continuous endpointing off the GPU
            # shared by SenseVoice, speaker recognition and the director.
            _shared_model = AutoModel(
                model=FSMN_VAD_MODEL_DIR, device="cpu", disable_update=True,
                disable_pbar=True, log_level='ERROR',
            )
            logger.info("FSMN-VAD loaded on CPU")
        return _shared_model


class FsmnVadStream:
    """One streaming VAD session. feed() 16kHz mono float32 chunks of exactly
    chunk_samples; get back [(event, sample_offset)] where offset counts
    samples fed so far in this session."""

    def __init__(self):
        self._cache = {}
        self._samples_fed = 0
        self._open = False  # speech segment started, end not yet seen

    @staticmethod
    def available():
        import os
        return os.path.isfile(os.path.join(FSMN_VAD_MODEL_DIR, 'model.pt'))

    def load(self):
        """Load the shared model once; raises on failure (caller falls back)."""
        _get_model()

    @property
    def chunk_samples(self):
        return int(TARGET_SAMPLE_RATE * FSMN_VAD_CHUNK_MS / 1000)

    def reset(self):
        self._cache = {}
        self._samples_fed = 0
        self._open = False

    def feed(self, chunk, is_final=False):
        """Feed one chunk (float32 mono 16k); return [(event, sample_offset)].

        The final call of a session may pass a short remainder with
        is_final=True to flush trailing segments."""
        model = _get_model()
        events = []
        with _shared_lock:
            res = model.generate(
                input=chunk, cache=self._cache, is_final=is_final,
                chunk_size=FSMN_VAD_CHUNK_MS,
                max_end_silence_time=FSMN_VAD_END_SILENCE_MS,
            )
        self._samples_fed += len(chunk)
        pairs = res[0]['value'] if res and res[0].get('value') else []
        for beg_ms, end_ms in pairs:
            # [beg, -1] marks a new segment; [-1, end] closes the open one;
            # a same-chunk short burst may arrive as [beg, end].
            if beg_ms >= 0 and not self._open:
                self._open = True
                events.append((EVENT_START, int(beg_ms) * TARGET_SAMPLE_RATE // 1000))
            if end_ms >= 0 and self._open:
                self._open = False
                events.append((EVENT_END, int(end_ms) * TARGET_SAMPLE_RATE // 1000))
        return events
