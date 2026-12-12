"""Real-time ASR and command processing pipeline.

Optimizations over original:
- Silero VAD pre-filtering (skip ASR on silence, save GPU cycles)
- Thread-safe model loading with locks
- Global singleton ONNX sessions
- Lazy model imports
"""
import base64
import difflib
import io
import json
import logging
import os
import queue
import re
import threading
import time
from uuid import uuid4
from typing import Optional
from app.control import IdentityEvidence, EvidenceSource
from concurrent.futures import ThreadPoolExecutor

from app.config import (
    DEFAULT_SIMILARITY_THRESHOLD, FUZZY_MATCH_THRESHOLD,
    AUDIO_NORMALIZE_PEAK, ASR_MAX_WORKERS, ASR_LATENCY_TARGET_MS,
    MAX_LOG_ENTRIES, MAX_TRANSCRIPT_ENTRIES, MAX_EMIT_LOG_ENTRIES,
    PROMPT_CACHE_TTL, TARGET_SAMPLE_RATE, SPEAKER_RESCUE_MARGIN,
    VAD_MAX_SPEECH_MS, SESSION_SMOOTH_GAP_S, SESSION_SMOOTH_MARGIN,
    SESSION_SMOOTH_MIN_STREAK, IR_DEBOUNCE_S,
    UTTERANCE_SPLIT_MIN_S, UTTERANCE_SPLIT_GAP_S,
    FSMN_VAD_CHUNK_MS, FSMN_VAD_END_SILENCE_MS, KWS_SPEAKER_MAX_AGE_S,
)

from app.textnorm import normalize as _t_normalize, negation_before as _t_negation, to_pinyin as _to_pinyin
from app.managers.asr_engine import ASREngine

logger = logging.getLogger(__name__)

# Lazy imports
torch = None
np = None


def _init_imports():
    global torch, np
    if torch is not None:
        return
    import torch as _torch
    import numpy as _np
    torch = _torch
    np = _np


class ListenManager:

    def __init__(self, user_manager=None, voiceprint_manager=None,
                 serial_manager=None, ir_code_manager=None, ppt_manager=None,
                 presentation_manager=None, html_ppt_manager=None):
        _init_imports()
        self._user_manager = user_manager
        self._speaker_tracker = None
        self._on_speaker_decision = None
        self._cached_fence = None
        self._cached_fence_lock = threading.Lock()
        self._listen_lifecycle_lock = threading.RLock()
        self._fence_refresher_stop = threading.Event()
        self._fence_refresher_thread = None
        self._fence_refresher_wake = threading.Event()
        self._vp_manager = voiceprint_manager
        self._serial_manager = serial_manager
        self._ir_manager = ir_code_manager
        self._ppt_manager = ppt_manager
        self._presentation_manager = presentation_manager
        self._html_ppt_manager = html_ppt_manager

        self._browser_listening = False   # 浏览器/WS 通道
        self._server_listening = False   # 服务器麦克风通道
        self._state_lock = threading.Lock()
        self.vad_threshold = 50
        self.mic_volume = 50
        self.similarity_threshold = DEFAULT_SIMILARITY_THRESHOLD
        self.fuzzy_match_threshold = FUZZY_MATCH_THRESHOLD
        # 恢复上次保存的阈值（settings 表，管理器在 init_db 前实例化需容错）
        try:
            from app import storage as _storage
            for attr, key, cast in (
                ('vad_threshold', 'threshold_vad', int),
                ('similarity_threshold', 'threshold_similarity', float),
                ('fuzzy_match_threshold', 'threshold_fuzzy', float),
            ):
                v = _storage.get_setting(key)
                if v is not None:
                    setattr(self, attr, cast(v))
        except Exception:
            pass
        self.logs = []
        self.transcript = []
        self.emit_logs = []
        self._log_seq = 0             # 日志单调序号 (/api/logs?after= 增量拉取)

        # ASR 引擎 (模型装载/切换/转写, 见 asr_engine.ASREngine)
        self._asr = ASREngine()
        self._process_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=ASR_MAX_WORKERS)
        self._prompt_cache = {}
        self._prompt_cache_ts = {}
        self._prompt_cache_gen = {}   # M11: 失效代际计数
        self._last_chunk_had_speech = False  # M1: 静音块日志去重
        self._highlight_cache = []           # L2: 高亮提示词缓存
        self._highlight_cache_ts = 0.0
        self._all_bound_cache = []           # 全用户绑定提示词 (30s TTL, KWS/流式匹配用)
        self._all_bound_cache_ts = 0.0
        # 会话平滑(仅演示模式): 连续同一说话人上下文内, 边际分数接续
        self._last_speaker = None
        self._speaker_streak = 0
        self._speaker_last_ts = 0.0
        # IR 发射防抖: (username, prompt) -> 上次发射时间戳
        self._ir_last_fire = {}

        # Server-side audio capture
        self._server_listening = False
        self._server_stream = None
        self._server_thread = None
        self._audio_hub = None
        self._track_adapter_registry = None
        from app.audio_tracks import CrossTrackBleedArbiter
        self._bleed_arbiter = CrossTrackBleedArbiter()
        # 识别/执行队列: 采集循环只入队, dispatcher 线程消费,
        # 识别期间 VAD/KWS/字幕继续喂入不停摆 (start 时创建)
        self._segment_queue = None
        self._dispatch_thread = None
        self._audio_buffer = []
        self._buffer_lock = threading.Lock()
        self._server_volume = 0
        self._server_lock = threading.Lock()
        self._audio_event = threading.Event()
        self._prompt_cache_lock = threading.Lock()  # Protect prompt cache
        self._pres_auto_latch = False  # 演示模式自动开启闩: 一次监听会话只自动开一次
        self._pres_auto_lock = threading.Lock()  # 闩锁竞态保护 (看门狗线程 vs 路由线程)
        self._dispatch_gen = 0         # dispatcher 代际: stop 超时残留旧线程时防止双线程消费
        self._ppt_watch_enabled = threading.Event()  # lifespan 就绪后才放行看门狗
        # PPT 联动看门狗: 检测到 PowerPoint/WPS 打开文稿即自动开启服务器监听
        threading.Thread(target=self._ppt_watch_loop, name="ppt-watch", daemon=True).start()

    def set_speaker_video_controller(self, controller):
        self._speaker_video_controller = controller

    def set_speaker_tracker(self, tracker, on_decision=None):
        self._speaker_tracker = tracker
        self._on_speaker_decision = on_decision

    @property
    def speaker_tracker(self):
        return self._speaker_tracker

    @staticmethod
    def _capture_metadata(audio_np, ended_at=None):
        ended_at = time.monotonic() if ended_at is None else ended_at
        return {"audio_id": uuid4().hex,
                "started_at": max(0.0, ended_at - len(audio_np) / TARGET_SAMPLE_RATE),
                "ended_at": ended_at}

    def _fence_publication_lock(self):
        # Serializes publishers only. Neither capture nor network I/O takes this lock.
        return self.__dict__.setdefault('_fence_publisher', threading.Lock())

    def _observe_presentation_generation(self, view):
        presentation = getattr(self, '_presentation_manager', None)
        generation = (view or {}).get('target_generations', {}).get('presentation')
        if presentation is not None and type(generation) is int and view.get('boot_epoch'):
            presentation.on_director_generation(view['boot_epoch'], generation)

    def refresh_fence_cache(self, ttl_ms=5000, *, _stop=None):
        from copy import deepcopy
        router = getattr(self, '_presentation_router', None)
        remote = getattr(self, '_remote_ir_authorizer', None)
        client = getattr(router, 'client', None) or getattr(remote, 'client', None)
        fetched_at = time.monotonic()
        with self._cached_fence_lock:
            version = getattr(self, '_fence_version', 0)
        try:
            fence = deepcopy(client.fetch_fence(ttl_ms=ttl_ms)) if client else None
            if fence is not None:
                fence['expires_at_monotonic'] = fetched_at + ttl_ms / 1000.0
        except Exception:
            fence = None
        with self._fence_publication_lock():
            with self._cached_fence_lock:
                if ((_stop is not None and _stop.is_set())
                        or version != getattr(self, '_fence_version', 0)):
                    return None
                previous = self._cached_fence
                if previous and any(previous.get(k) != (fence or {}).get(k)
                                    for k in ('boot_epoch','recognition_session_id','target_generations')):
                    self._cached_fence = None
            # Invalidate in-flight hits before any new capture can freeze this
            # generation. A slow script lock must never block the audio thread.
            self._observe_presentation_generation(fence)
            with self._cached_fence_lock:
                if ((_stop is not None and _stop.is_set())
                        or version != getattr(self, '_fence_version', 0)):
                    return None
                self._cached_fence = fence
                controller = getattr(self, '_speaker_video_controller', None)
                if controller is not None:
                    controller.observe_fence(fence)
        return deepcopy(fence)

    def _watch_control_changes(self, client, stop, wake):
        """Wait off the audio and refresh threads. A notice is never itself a fence."""
        while not stop.is_set():
            with self._cached_fence_lock:
                prior = self._cached_fence
            if prior is None:
                stop.wait(0.025)
                continue
            try:
                observed = client.wait_for_control_change(prior)
                if observed is None:
                    continue
            except Exception:
                # The normal refresh also covers older Directors and reconnects.
                # Never stamp a queued utterance with a fence fetched after capture.
                stop.wait(0.25)
                wake.set()
                continue
            with self._fence_publication_lock():
                with self._cached_fence_lock:
                    current = self._cached_fence
                    if stop.is_set() or current is None:
                        continue
                    fields = ('boot_epoch', 'recognition_session_id', 'target_generations')
                    if any(current.get(k) != prior.get(k) for k in fields):
                        continue  # A concurrent refresh already discovered a change.
                    self._fence_version = getattr(self, '_fence_version', 0) + 1
                    self._cached_fence = None
                    controller = getattr(self, '_speaker_video_controller', None)
                    if controller is not None and (
                            observed['boot_epoch'] != prior['boot_epoch']
                            or observed['recognition_session_id'] != prior['recognition_session_id']
                            or observed['target_generations']['program'] != prior['target_generations']['program']):
                        controller.observe_fence(None)
                # A notice can cancel old work immediately, never authorize new work.
                self._observe_presentation_generation(observed)
            wake.set()

    def _fence_refresher_loop(self, stop):
        while not stop.is_set():
            self.refresh_fence_cache(_stop=stop)
            wake = getattr(self, "_fence_refresher_wake", stop)
            wake.wait(1.0)
            if wake is not stop:
                wake.clear()

    def _lifecycle_lock(self):
        # setdefault publishes one lock even for __new__-constructed test instances.
        return self.__dict__.setdefault('_listen_lifecycle_lock', threading.RLock())

    def _sync_fence_refresher(self):
        with self._lifecycle_lock():
            self._sync_fence_refresher_locked()

    def _sync_fence_refresher_locked(self):
        active = bool(getattr(self, 'browser_listening', False)
                      or getattr(self, '_server_listening', False))
        router = getattr(self, '_presentation_router', None)
        remote = getattr(self, '_remote_ir_authorizer', None)
        if active and (getattr(router, 'client', None) or getattr(remote, 'client', None)):
            thread = getattr(self, '_fence_refresher_thread', None)
            if thread and thread.is_alive() and not self._fence_stop_event.is_set():
                return
            stop_event = threading.Event()
            self._fence_stop_event = self._fence_refresher_stop = stop_event
            self._fence_refresher_wake = threading.Event()
            thread = threading.Thread(target=self._fence_refresher_loop,
                                      args=(stop_event,), name='fence-refresher', daemon=True)
            self._fence_thread = self._fence_refresher_thread = thread
            thread.start()
            client = getattr(router, 'client', None) or getattr(remote, 'client', None)
            if callable(getattr(type(client), 'wait_for_control_change', None)):
                self._fence_watch_thread = threading.Thread(
                    target=self._watch_control_changes,
                    args=(client, stop_event, self._fence_refresher_wake),
                    name='director-generation-watch', daemon=True)
                self._fence_watch_thread.start()
        elif not active:
            stop = getattr(self, '_fence_stop_event', None)
            if stop is not None:
                stop.set()
            wake = getattr(self, '_fence_refresher_wake', None)
            if wake is not None:
                wake.set()
            self._fence_thread = self._fence_refresher_thread = None
            with self._cached_fence_lock:
                self._fence_version = getattr(self, '_fence_version', 0) + 1
                self._cached_fence = None
                controller = getattr(self, '_speaker_video_controller', None)
                if controller is not None:
                    controller.observe_fence(None)

    def _capture_control_fence(self, ttl_ms=5000):
        captured_at = time.monotonic()
        router = getattr(self, '_presentation_router', None)
        remote = getattr(self, '_remote_ir_authorizer', None)
        client = getattr(router, 'client', None) or getattr(remote, 'client', None)
        try:
            if client is not None:
                from copy import deepcopy
                with self._cached_fence_lock:
                    cached = self._cached_fence
                    if cached and captured_at < cached['expires_at_monotonic']:
                        return {**deepcopy(cached), 'captured_at': captured_at}
                return None
            authority = getattr(router, 'authority', None) or getattr(self, '_control_authority', None)
            if authority is not None:
                if not authority.strict_fencing:
                    from app.control import ControlTarget
                    generations = {}
                    for target in ControlTarget:
                        epoch, generation, issued = authority.capture_auto_fence(target)
                        generations[target.value] = generation
                    return dict(boot_epoch=epoch, target_generations=generations,
                                issued_monotonic=issued, captured_at=captured_at, ttl_ms=ttl_ms)
                fence = authority.issue_fence(ttl_ms)
                return dict(boot_epoch=fence.boot_epoch, recognition_session_id=fence.recognition_session_id,
                            fence_id=fence.fence_id, target_generations=dict(fence.target_generations),
                            ttl_ms=ttl_ms, captured_at=captured_at, issued_monotonic=captured_at)
        except Exception:
            pass
        return None

    def _freeze_capture(self, meta=None):
        meta = dict(meta or {})
        meta.setdefault('capture_ended_at', meta.get('ended_at', time.monotonic()))
        meta.setdefault('ended_at', meta['capture_ended_at'])
        meta.setdefault('started_at', meta['ended_at'])
        meta.setdefault('audio_id', uuid4().hex)
        if 'fence' not in meta:
            if any(k in meta for k in ('boot_epoch', 'fence_id', 'expected_generation')):
                meta['fence'] = {k: meta[k] for k in ('boot_epoch', 'recognition_session_id',
                    'fence_id', 'expected_generation', 'issued_monotonic') if k in meta}
            else:
                meta['fence'] = self._capture_control_fence()
        return meta

    def _capture_action_fields(self, meta, target):
        from app.control.director_client import _snapshot_fields
        meta = meta or {}
        fence = meta.get('fence')
        fields = _snapshot_fields(fence, target)
        fields.update({k: meta[k] for k in ('boot_epoch', 'recognition_session_id', 'fence_id',
                       'expected_generation', 'issued_monotonic') if k in meta})
        ended_at = meta.get('capture_ended_at', meta.get('ended_at'))
        fields['capture_age_ms'] = (max(0, int(round((time.monotonic() - ended_at) * 1000)))
                                    if ended_at is not None else 0)
        if fence and 'issued_monotonic' in fence:
            fields['issued_monotonic'] = fence['issued_monotonic']
        return fields

    def _auto_start_presentation(self):
        """联动开启演示模式 (服务器监听开启时调用, PPT 已打开才有意义)。
        一次性闩: 真正尝试开启后置闩——用户在「PPT绑定」页手动关闭后不被反抢;
        PPT 关闭或监听重新开启时闩复位。PPT 尚未打开时不消耗闩 (看门狗会在
        PPT 打开后再触发, 覆盖「先开录音后开 PPT」的时序)。"""
        with self._pres_auto_lock:
            if self._pres_auto_latch:
                return
            pres = self._presentation_manager
            if pres is None:
                return
            if pres.active:
                self._pres_auto_latch = True  # 本就在运行: 本会话不再自动动它
                return
            ppt_ok = False
            try:
                router = getattr(self, '_presentation_router', None)
                st = router.get_status(probe_native=True) if router is not None else {}
                ppt_ok = bool(st.get("running") and st.get("presentation_count"))
            except Exception:
                ppt_ok = False
            if not ppt_ok:
                # 不消耗闩: 看门狗会在 PPT 打开后再触发 (覆盖先录音后开 PPT)
                self.log("[自动] 服务器监听已开启，未检测到打开的 PPT/WPS 文稿，"
                         "演示模式待 PPT 打开后自动开启")
                return
            self._pres_auto_latch = True  # 锁内置位, 并发方不会再进入
        try:
            ok, msg = pres.start()  # 默认只认关键词 + 按页码跟页(前进窗口)
            if ok:
                self.log("[自动] 服务器监听已开启，演示模式（只认关键词·按页码跟页）已自动开启；"
                         "可在「PPT绑定」页手动关闭")
            else:
                self.log(f"[自动] 演示模式自动开启失败: {msg}")
        except Exception as e:
            logger.warning(f"auto presentation start failed: {e}")

    def _ppt_watch_loop(self):
        """探测 PPT 开启状态, 打开即自动录音 (AUTO_LISTEN_WITH_PPT)。
        只探测已运行实例 (allow_launch=False), 绝不拉起进程;
        lifespan 就绪前挂起(_ppt_watch_enabled), 关闭路径置回防止复活监听;
        PPT 不在场时探测退避到 3 倍间隔, 降低常态后台开销。
        手动停止后同一份 PPT 不再自动重启 (latch), 关闭 PPT 后复位。"""
        from app.config import AUTO_LISTEN_WITH_PPT, PPT_WATCH_INTERVAL_S
        latched = False
        while True:
            if not self._ppt_watch_enabled.is_set():
                time.sleep(1.0)
                continue
            time.sleep(PPT_WATCH_INTERVAL_S)
            try:
                if not AUTO_LISTEN_WITH_PPT or self._ppt_manager is None:
                    continue
                router = getattr(self, '_presentation_router', None)
                if router is not None:
                    if router.selected_backend != 'native':
                        continue
                    st = router.get_status(probe_native=True)
                else:
                    st = self._ppt_manager.get_status()
                ppt_open = bool(st.get("running") and st.get("presentation_count"))
                if not ppt_open:
                    latched = False
                    with self._pres_auto_lock:
                        self._pres_auto_latch = False  # PPT 关闭: 联动闩复位
                    # 闲时退避: PPT 持续不在场时探测间隔 ×3, 探测到即恢复快节奏
                    time.sleep(PPT_WATCH_INTERVAL_S * 2)
                    continue
                if self.server_listening:
                    # 监听先于 PPT 打开的时序: PPT 一开就补开演示模式 (闩内一次性)
                    self._auto_start_presentation()
                    continue
                if latched:
                    continue
                latched = True  # 先置位防重入/防失败后每 3s 刷屏
                ok, msg = self.start_server_listen()  # 内部联动自动开演示模式
                if ok:
                    self.log("[自动] 检测到 PPT/WPS 已打开文稿，服务器监听已自动开启")
                else:
                    self.log(f"[自动] 检测到 PPT/WPS 已打开文稿，但服务器监听启动失败: {msg}")
            except Exception as e:
                logger.warning(f"ppt watch error: {e}")

    @property
    def is_listening(self):
        """任一采集通道激活（对外状态展示用）。"""
        with self._state_lock:
            return self._browser_listening or self._server_listening

    @property
    def browser_listening(self):
        with self._state_lock:
            return self._browser_listening

    @property
    def server_listening(self):
        return self._server_listening

    @browser_listening.setter
    def browser_listening(self, value):
        with self._state_lock:
            self._browser_listening = value

    def set_managers(self, user_manager, voiceprint_manager, serial_manager,
                     ir_code_manager, ppt_manager, presentation_manager=None,
                     html_ppt_manager=None):
        self._user_manager = user_manager
        self._vp_manager = voiceprint_manager
        self._serial_manager = serial_manager
        self._ir_manager = ir_code_manager
        self._ppt_manager = ppt_manager
        self._presentation_manager = presentation_manager
        self._html_ppt_manager = html_ppt_manager

    # --- ASR 引擎 facade (状态属性与委托, routes/前端契约不变) ---
    AVAILABLE_MODELS = ASREngine.AVAILABLE_MODELS

    @property
    def current_model(self):
        return self._asr.current_model

    @property
    def _model_loaded(self):
        return self._asr._model_loaded

    @property
    def _manual_unloaded(self):
        return self._asr._manual_unloaded

    @property
    def _gpu_available(self):
        return self._asr._gpu_available

    def get_available_models(self):
        return self._asr.get_available_models()

    def get_current_model(self):
        return self._asr.get_current_model()

    def set_model(self, model_id):
        return self._asr.set_model(model_id)

    def unload_asr_model(self):
        return self._asr.unload_asr_model()

    def load_asr_model(self):
        return self._asr.load_asr_model()

    def get_gpu_status(self):
        return self._asr._gpu_available

    def _transcribe(self, audio_bytes, waveform=None):
        return self._asr.transcribe(audio_bytes, waveform=waveform)

    def _ppt_goto(self, page, click=0, *, source="auto", utterance_id=None,
                  evidence_id=None, boot_epoch=None, expected_generation=None,
                  issued_monotonic=None, recognition_session_id=None, fence_id=None,
                  capture_age_ms=0, ttl_ms=3000, capture_meta=None):
        """Manual and voice control share the same explicitly selected backend."""
        router = getattr(self, '_presentation_router', None)
        if router is None:
            return False, "演示路由未就绪"
        if capture_meta is not None:
            fields = self._capture_action_fields(capture_meta, 'presentation')
            boot_epoch = fields.get('boot_epoch')
            expected_generation = fields.get('expected_generation')
            recognition_session_id = fields.get('recognition_session_id')
            fence_id = fields.get('fence_id')
            issued_monotonic = fields.get('issued_monotonic')
            capture_age_ms = fields['capture_age_ms']
            if not boot_epoch and getattr(router, 'authority', None) is not None:
                return False, 'missing_frozen_fence'
        if getattr(router, 'is_remote', False):
            return router.execute('goto', page, click, source=source, utterance_id=utterance_id,
                                  evidence_id=evidence_id, boot_epoch=boot_epoch,
                                  recognition_session_id=recognition_session_id, fence_id=fence_id,
                                  expected_generation=expected_generation,
                                  capture_age_ms=capture_age_ms, ttl_ms=ttl_ms, require_frozen_fence=True)
        if getattr(router, 'authority', None) is None:
            return router.execute('goto', page, click)
        return router.execute('goto', page, click, source=source, utterance_id=utterance_id,
                              evidence_id=evidence_id, boot_epoch=boot_epoch,
                              expected_generation=expected_generation,
                              issued_monotonic=issued_monotonic, recognition_session_id=recognition_session_id,
                              fence_id=fence_id, capture_age_ms=capture_age_ms, ttl_ms=ttl_ms)

    def _ppt_step(self, action, *, source="auto", utterance_id=None,
                  evidence_id=None, boot_epoch=None, expected_generation=None,
                  issued_monotonic=None, recognition_session_id=None, fence_id=None,
                  capture_age_ms=0, ttl_ms=3000, capture_meta=None):
        """Manual and voice control share the same explicitly selected backend."""
        if action not in ('next', 'prev'):
            return False, 'invalid_action'
        router = getattr(self, '_presentation_router', None)
        if router is None:
            return False, "演示路由未就绪"
        if capture_meta is not None:
            fields = self._capture_action_fields(capture_meta, 'presentation')
            boot_epoch = fields.get('boot_epoch')
            expected_generation = fields.get('expected_generation')
            recognition_session_id = fields.get('recognition_session_id')
            fence_id = fields.get('fence_id')
            issued_monotonic = fields.get('issued_monotonic')
            capture_age_ms = fields['capture_age_ms']
            if not boot_epoch and getattr(router, 'authority', None) is not None:
                return False, 'missing_frozen_fence'
        if getattr(router, 'is_remote', False):
            return router.execute(action, None, 0, source=source, utterance_id=utterance_id,
                                  evidence_id=evidence_id, boot_epoch=boot_epoch,
                                  recognition_session_id=recognition_session_id, fence_id=fence_id,
                                  expected_generation=expected_generation,
                                  capture_age_ms=capture_age_ms, ttl_ms=ttl_ms, require_frozen_fence=True)
        if getattr(router, 'authority', None) is None:
            return router.execute(action, None, 0, source=source, utterance_id=utterance_id)
        return router.execute(action, None, 0, source=source, utterance_id=utterance_id,
                              evidence_id=evidence_id, boot_epoch=boot_epoch,
                              expected_generation=expected_generation,
                              issued_monotonic=issued_monotonic, recognition_session_id=recognition_session_id,
                              fence_id=fence_id, capture_age_ms=capture_age_ms, ttl_ms=ttl_ms)

    @staticmethod
    def _match_relative_ppt_command(text) -> Optional[str]:
        text_n = _t_normalize(text)
        if not text_n:
            return None
        next_phrases = ("下一页", "下一张", "下页", "往后翻", "翻下一页", "翻到下一页")
        prev_phrases = ("上一页", "上一张", "上页", "往前翻", "翻上一页", "返回上一页")

        def matches(phrases):
            for phrase in phrases:
                start = 0
                while True:
                    idx = text_n.find(phrase, start)
                    if idx < 0:
                        break
                    prefix = text_n[:idx]
                    # A negated verb also negates its embedded short command.
                    for verb in ("翻到", "返回", "翻"):
                        if prefix.endswith(verb):
                            prefix = prefix[:-len(verb)]
                            break
                    if not (idx > 0 and _t_negation(prefix)):
                        return True
                    start = idx + 1
            return False

        next_hit, prev_hit = matches(next_phrases), matches(prev_phrases)
        if next_hit == prev_hit:
            return None
        return 'next' if next_hit else 'prev'

    def _persist_setting(self, key, value):
        try:
            from app import storage as _storage
            _storage.set_setting(key, str(value))
        except Exception:
            pass

    def log(self, message):
        with self._process_lock:
            self._log_seq += 1
            entry = {"time": time.strftime("%H:%M:%S"), "message": message,
                     "seq": self._log_seq}
            self.logs.append(entry)
            if len(self.logs) > MAX_LOG_ENTRIES:
                self.logs = self.logs[-MAX_LOG_ENTRIES:]
        logger.info(message)

    def _ws_push(self, msg_type, data):
        """Push structured data to frontend via WebSocket log queue."""
        try:
            # 必须从 routes 取: routes 是叶子模块; 从 app.main 取会把 app.main
            # 整个再导入一遍 (python -m app.main 下触发双份管理器实例化)
            from app.api.routes import _log_queue
            _log_queue.put_nowait("\x00JSON:" + json.dumps({"type": msg_type, "data": data}))
        except Exception:
            pass

    def add_emit_log(self, username, prompt, success, ir_bytes=None, error=None):
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "username": username,
            "prompt": prompt,
            "success": success,
        }
        if ir_bytes is not None:
            entry["ir_bytes"] = ir_bytes
        if error:
            entry["error"] = error
        with self._process_lock:
            self.emit_logs.append(entry)
            if len(self.emit_logs) > MAX_EMIT_LOG_ENTRIES:
                self.emit_logs = self.emit_logs[-MAX_EMIT_LOG_ENTRIES:]
        self._ws_push("emit_log", entry)

    def get_emit_logs(self):
        with self._process_lock:
            return list(reversed(self.emit_logs))

    def clear_emit_logs(self):
        with self._process_lock:
            self.emit_logs = []

    def start_listen(self):
        with self._lifecycle_lock():
            self.browser_listening = True
            self._sync_fence_refresher_locked()
        self.log("Listening started")
        return True

    def stop_listen(self):
        # 只停浏览器/WS 通道，不影响服务器麦克风采集
        with self._lifecycle_lock():
            self.browser_listening = False
            self._sync_fence_refresher_locked()
        self.log("Listening stopped")
        return True

    def get_vad_threshold(self):
        return self.vad_threshold

    def set_vad_threshold(self, value):
        self.vad_threshold = max(0, min(100, int(value)))
        self._persist_setting('threshold_vad', self.vad_threshold)
        return self.vad_threshold

    def get_mic_volume(self):
        return self.mic_volume

    def set_mic_volume(self, value):
        self.mic_volume = max(0, min(100, int(value)))
        return self.mic_volume

    def get_similarity_threshold(self):
        return int(self.similarity_threshold * 100)

    def set_similarity_threshold(self, value):
        self.similarity_threshold = max(0.0, min(1.0, int(value) / 100.0))
        self._persist_setting('threshold_similarity', self.similarity_threshold)
        return int(self.similarity_threshold * 100)

    def get_fuzzy_match_threshold(self):
        return int(self.fuzzy_match_threshold * 100)

    def set_fuzzy_match_threshold(self, value):
        self.fuzzy_match_threshold = max(0.0, min(1.0, int(value) / 100.0))
        self._persist_setting('threshold_fuzzy', self.fuzzy_match_threshold)
        return int(self.fuzzy_match_threshold * 100)

    def get_transcript(self):
        with self._process_lock:
            return list(reversed(self.transcript[-100:]))

    def clear_transcript(self):
        with self._process_lock:
            self.transcript = []

    def add_transcript(self, text, matched_prompt, user=None, status=None, actions=None):
        with self._process_lock:
            entry = {
                "time": time.strftime("%H:%M:%S"),
                "text": text,
                "matched_prompt": matched_prompt,
            }
            if user:
                entry["user"] = user
            if status:
                entry["status"] = status
            if actions:
                entry["actions"] = actions
            self.transcript.append(entry)
            if len(self.transcript) > MAX_TRANSCRIPT_ENTRIES:
                self.transcript = self.transcript[-MAX_TRANSCRIPT_ENTRIES:]
        # Push via WebSocket for instant frontend update
        self._ws_push("transcript", entry)

    def get_logs(self):
        with self._process_lock:
            return list(reversed(self.logs[-200:]))

    def get_logs_after(self, after_seq):
        """增量日志: seq > after_seq 的条目 (最新在前, 截断 200), 附当前最大 seq。"""
        with self._process_lock:
            items = [e for e in self.logs if e.get('seq', 0) > after_seq]
            return list(reversed(items[-200:])), self._log_seq

    def _asr_job(self, audio_bytes, waveform, submitted_at=None):
        """executor 任务: ASR 转写, 返回 (text, 耗时ms); 异常就地捕获。"""
        t0 = time.perf_counter()
        try:
            result = self._transcribe(audio_bytes, waveform=waveform)
        except Exception as e:
            logger.error(f"ASR error: {e}")
            result = ""
        worker_ms = (time.perf_counter() - t0) * 1000
        if submitted_at is not None:
            queue_ms = (t0 - submitted_at) * 1000
            if queue_ms >= 1 and queue_ms + worker_ms >= ASR_LATENCY_TARGET_MS:
                logger.info("ASR executor latency completed_unix_ms=%d worker=%d queue_ms=%.1f inference_ms=%.1f",
                            int(time.time() * 1000), threading.get_ident(), queue_ms, worker_ms)
        return result, worker_ms

    def _vp_job(self, waveform_tensor):
        """executor 任务: 声纹嵌入提取, 返回 (embedding|None, 耗时ms)。"""
        t0 = time.perf_counter()
        try:
            if not self._vp_manager:
                return None, 0.0
            if self._vp_manager._manual_unloaded:
                self.log("声纹模型已手动卸载，跳过说话人识别")
                return None, (time.perf_counter() - t0) * 1000
            if not self._vp_manager.loaded:
                self._vp_manager.load_model()
            return (self._vp_manager.extract_embedding(waveform_tensor),
                    (time.perf_counter() - t0) * 1000)
        except Exception as e:
            logger.error(f"VP error: {e}")
            return None, (time.perf_counter() - t0) * 1000

    def process_audio_array(self, audio_np, speech_segments=None, capture_meta=None):
        """Process numpy audio array directly (for server-side capture).
        Skips base64/WAV encoding/decoding and VAD (already done by caller).
        speech_segments: 调用方已算好的 Silero 段边界, 免去分句时的二次全段推理。"""
        capture_meta = self._freeze_capture(capture_meta if capture_meta is not None else self._capture_metadata(audio_np))
        if not self._server_listening:
            return {"status": "ignored", "reason": "Server listening stopped"}

        if not self._model_loaded.get(self.current_model):
            if self._manual_unloaded:
                self.log("ASR 模型已手动卸载，跳过识别（点击「装载」恢复）")
                return {"status": "ignored", "reason": "ASR model unloaded"}
            self.load_asr_model()

        # 粘句切分: 连续语流粘成的长段在内部停顿处切开, 逐句独立识别与匹配,
        # 口令不再等整段结束, 多遍口令各自触发, 混音也不再拖垮单句声纹。
        parts = self._split_utterance(audio_np, speech_segments)
        if len(parts) > 1:
            self.log(f"[分句] 长段按内部停顿切成 {len(parts)} 句")
        result = {"status": "processed", "text": ""}
        offset = 0
        for idx, part in enumerate(parts):
            meta = capture_meta
            if len(parts) > 1:
                span = capture_meta["ended_at"] - capture_meta["started_at"]
                meta = {**capture_meta, "audio_id": f"{capture_meta['audio_id']}:{idx}",
                        "started_at": capture_meta["started_at"] + span * offset / len(audio_np),
                        "ended_at": capture_meta["started_at"] + span * (offset + len(part)) / len(audio_np)}
            result = self._dispatch_array_single(part, capture_meta=meta)
            offset += len(part)
        return result

    def _dispatch_array_single(self, audio_np, capture_meta=None):
        return self._recognize_utterance(audio_np, capture_meta)

    def _recognize_utterance(self, waveform, capture_meta, audio_bytes=None):
        """两路推理并行。台词跟页在等声纹结果前执行。"""
        started = time.perf_counter()
        max_val = float(np.nanmax(np.abs(waveform))) if waveform.size else 0.0
        if np.isfinite(max_val) and max_val > 0:
            waveform = waveform / max_val * AUDIO_NORMALIZE_PEAK
        meta = capture_meta or {}
        pinned_direct = len(meta.get("candidate_users") or ()) == 1 and not meta.get("verify_voiceprint")

        asr_future = self._executor.submit(self._asr_job, audio_bytes, waveform, time.perf_counter())
        vp_future = None if pinned_direct else self._executor.submit(
            self._vp_job, torch.from_numpy(waveform).float().unsqueeze(0))
        try:
            text, asr_ms = asr_future.result(timeout=15)
        except Exception as e:
            logger.error(f"ASR timeout: {e}")
            asr_future.cancel()
            text, asr_ms = "", 0.0
        return self._identify_and_execute(
            text, None, utterance_s=waveform.shape[-1] / TARGET_SAMPLE_RATE,
            capture_meta=capture_meta, voiceprint_future=vp_future, asr_ms=asr_ms,
            recognition_started=started if audio_bytes is None else None)

    def _split_utterance(self, audio_np, speech_segments=None):
        """按内部真实停顿把长音频切成子句; 返回非空列表(至少原样一段)。

        句界取两段语音之间静音的中点, 切片连续覆盖原音频的每个样本,
        不丢任何音频; <200ms 的碎段(咳嗽等)并入前一句, 不单独成句。
        speech_segments: 上游已算好的 Silero 段 (与整段复核共用一次推理)。
        """
        dur = len(audio_np) / TARGET_SAMPLE_RATE
        if dur < UTTERANCE_SPLIT_MIN_S:
            return [audio_np]
        segs = speech_segments
        if segs is None:
            try:
                from app.vad import get_speech_segments
                segs = get_speech_segments(audio_np, sample_rate=TARGET_SAMPLE_RATE)
            except Exception as e:
                logger.warning(f"utterance split VAD failed, keep whole: {e}")
                return [audio_np]
        if not segs or len(segs) < 2:
            return [audio_np]  # VAD 认为整段是一句连续语音, 不强行切
        min_gap = int(UTTERANCE_SPLIT_GAP_S * TARGET_SAMPLE_RATE)
        bounds = [0]
        prev_end = segs[0]['end']
        for seg in segs[1:]:
            if seg['start'] - prev_end >= min_gap:
                bounds.append((prev_end + seg['start']) // 2)
            prev_end = max(prev_end, seg['end'])
        bounds.append(len(audio_np))
        if len(bounds) <= 2:
            return [audio_np]
        parts = [audio_np[lo:hi] for lo, hi in zip(bounds, bounds[1:])]
        merged = []
        min_part = int(0.2 * TARGET_SAMPLE_RATE)
        for part in parts:
            if merged and len(part) < min_part:
                merged[-1] = np.concatenate([merged[-1], part])
            else:
                merged.append(part)
        return merged

    def process_audio(self, audio_base64, track_id=None):
        """Process base64 audio (browser/WS channel)."""
        return self.process_audio_bytes(base64.b64decode(audio_base64), track_id=track_id)

    def process_audio_bytes(self, audio_bytes, track_id=None):
        """Process raw audio bytes with Silero VAD pre-filtering (browser/WS channel)."""
        capture_ended_at = time.monotonic()
        frozen = self._freeze_capture({"capture_ended_at": capture_ended_at})
        if not self.browser_listening:
            return {"status": "ignored", "reason": "Not listening"}

        if not self._model_loaded.get(self.current_model):
            if self._manual_unloaded:
                self.log("ASR 模型已手动卸载，跳过识别（点击「装载」恢复）")
                return {"status": "ignored", "reason": "ASR model unloaded"}
            self.load_asr_model()

        # Preprocess audio
        waveform = self._preprocess_audio(audio_bytes)

        if waveform is None:
            self.log("Audio preprocessing failed")
            return {"status": "processed", "text": ""}

        capture_meta = {**self._capture_metadata(waveform, capture_ended_at), **frozen}
        browser_track, browser_persisted = self._resolve_browser_track(track_id=track_id, return_persisted=True)
        if browser_track is None:
            return {"status": "ignored", "reason": "browser_track_unavailable"}
        capture_meta.setdefault("track_id", browser_track.track_id)
        capture_meta.setdefault("adapter", browser_track.adapter)
        capture_meta.setdefault("candidate_users", list(browser_track.candidate_users))
        capture_meta.setdefault("verify_voiceprint", bool(browser_track.verify_voiceprint))
        capture_meta.setdefault("track_persisted", bool(browser_persisted))

        # Apply configured browser track gain before VAD/ASR.
        from app.audio_tracks import extract_channel
        waveform, raw_peak, _clipping = extract_channel(waveform, 'mono', gain=browser_track.gain)

        # --- Silero VAD pre-filter ---
        vad_start = time.perf_counter()
        from app.vad import is_speech
        has_speech, speech_ratio = is_speech(waveform, sample_rate=TARGET_SAMPLE_RATE)
        vad_time = (time.perf_counter() - vad_start) * 1000

        arbiter = self._get_bleed_arbiter()
        # Record 100ms RMS envelope chunks matching server tracks so envelope correlation works symmetrically.
        chunk_len = 1600
        chunk_snrs = []
        n_samples = len(waveform)
        if n_samples > 0:
            n_chunks = max(1, (n_samples + chunk_len - 1) // chunk_len)
            started_at = capture_meta["started_at"]
            ended_at = capture_meta["ended_at"]
            span = max(0.0, ended_at - started_at)
            for idx in range(n_chunks):
                sub = waveform[idx * chunk_len:(idx + 1) * chunk_len]
                sub_rms = float(np.sqrt(np.mean(sub ** 2))) if sub.size else 0.0
                chunk_ts = started_at + span * ((idx + 1) / n_chunks)
                _nf, c_snr = arbiter.record_frame(browser_track.track_id, chunk_ts, sub_rms, bool(has_speech))
                chunk_snrs.append(c_snr)
        seg_snr = float(np.percentile(chunk_snrs, 75)) if chunk_snrs else 0.0

        if not has_speech:
            # M1: 浏览器后台每秒上传静音块, 仅在"有语音→无语音"切换时记一次
            if self._last_chunk_had_speech:
                self.log(f"No speech detected (VAD: {vad_time:.0f}ms, ratio: {speech_ratio:.2f})")
            self._last_chunk_had_speech = False
            return {"status": "processed", "text": "", "vad_filtered": True}
        self._last_chunk_had_speech = True

        # Cross-track bleed arbitration unified with server tracks.
        try:
            from app import storage as _storage
            bleed_cfg = _storage.get_multi_track_bleed_config()
        except Exception:
            bleed_cfg = {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0}
        bleed_enabled = bool(bleed_cfg.get('enabled', True))
        bleed_window_ms = int(bleed_cfg.get('window_ms', 200))
        if (bleed_enabled and bleed_window_ms > 0
                and (self._server_listening or self._has_multiple_enabled_tracks()
                     or arbiter.has_other_tracks(browser_track.track_id))):
            # Brief bounded wait so overlapping server 100ms chunks / concurrent browser uploads
            # finish recording into the shared arbiter before bleed suppression is evaluated.
            time.sleep(min(bleed_window_ms, 200) / 1000.0)
        suppressed, winner, margin = arbiter.should_suppress(
            browser_track.track_id, capture_meta["started_at"], capture_meta["ended_at"], seg_snr,
            enabled=bleed_enabled,
            window_ms=bleed_window_ms,
            snr_margin_db=float(bleed_cfg.get('snr_margin_db', 6.0)),
            turn_taking=self._presentation_turn_taking(),
        )
        if suppressed:
            self.log(f"[防串音] 抑制浏览器轨 {browser_track.track_id} (SNR {seg_snr:.1f}dB, 低于主轨 {winner} {margin:.1f}dB)")
            return {"status": "ignored", "reason": "bleed_suppressed", "winner_track_id": winner}

        return self._recognize_utterance(waveform, capture_meta, audio_bytes)

    def _fire_ir_for_prompt(self, identified_user, matched_prompt, capture_meta=None):
        """Shared automatic IR path: debounce, authorize, commit, send once, report."""
        if not self._ir_manager:
            return None
        ir_code = self._ir_manager.get_codes(identified_user).get(matched_prompt)
        if not ir_code or not self._serial_manager:
            return None
        if not self._serial_manager.get_status()['is_bound']:
            # 视频导播模式 (TV2 联动开启) 下不接红外串口属正常状态，静默跳过避免误报红外失败
            try:
                from app import storage as _storage
                if _storage.get_auto_video_mode() != 'off':
                    return None
            except Exception:
                pass
            self.add_emit_log(identified_user, matched_prompt, False, error="Port not connected")
            return {"type": "IR", "success": False, "error": "Port not connected"}
        from app.control import ActionProposal, ActionSource, ActionStatus, ControlTarget
        from uuid import uuid4

        remote_ir = getattr(self, '_remote_ir_authorizer', None)
        authority = (getattr(getattr(self, '_presentation_router', None), 'authority', None)
                     or getattr(self, '_control_authority', None)) if remote_ir is None else None
        receipt = None
        grant = {}
        send_deadline = None
        gate_error = None
        key = (identified_user, matched_prompt)
        now = time.time()
        with self._process_lock:
            last = self._ir_last_fire.get(key, 0.0)
            suppress = now - last < IR_DEBOUNCE_S
            if not suppress:
                if remote_ir is not None:
                    try:
                        started = time.monotonic()
                        fields = self._capture_action_fields(capture_meta, 'ir')
                        fields.pop('issued_monotonic', None)
                        ok_grant, grant = remote_ir.request_grant(ir_code, matched_prompt,
                            **fields, require_frozen_fence=True)
                        if not ok_grant or grant.get('status') != 'executing' or not grant.get('action_id'):
                            gate_error = grant.get('reason') or 'ir_authorization_failed'
                        else:
                            window = grant.get('max_send_ms', 3000)
                            if type(window) is not int or window < 0:
                                gate_error = 'send_window_expired'
                            else:
                                send_deadline = min(started + window / 1000,
                                                    grant.get('_send_deadline_monotonic', started + 3.0))
                                if time.monotonic() >= send_deadline:
                                    gate_error = 'send_window_expired'
                    except Exception:
                        gate_error = 'ir_authorization_failed'
                elif authority is not None:
                    try:
                        if capture_meta is not None:
                            fencing = self._capture_action_fields(capture_meta, 'ir')
                            if not fencing.get('boot_epoch'):
                                raise ValueError('missing_frozen_fence')
                            if authority.strict_fencing:
                                fencing.pop('issued_monotonic', None)
                            else:
                                fencing = {k: v for k, v in fencing.items() if k in
                                           ('boot_epoch', 'expected_generation', 'issued_monotonic')}
                        elif authority.strict_fencing:
                            fence = authority.issue_fence(3000)
                            fencing = dict(boot_epoch=fence.boot_epoch, recognition_session_id=fence.recognition_session_id,
                                           fence_id=fence.fence_id, expected_generation=fence.target_generations['ir'], capture_age_ms=0)
                        else:
                            epoch, generation, issued = authority.capture_auto_fence(ControlTarget.IR)
                            fencing = dict(boot_epoch=epoch, expected_generation=generation,
                                           issued_monotonic=issued)
                        request_id = uuid4().hex
                        receipt = authority.submit(ActionProposal(
                            target=ControlTarget.IR, action_kind='send_ir',
                            desired_state={'ir_code': ir_code, 'prompt': matched_prompt},
                            source=ActionSource.AUTO, request_id=request_id,
                            utterance_id=request_id, ttl_ms=3000, **fencing))
                        if receipt.status == ActionStatus.ACCEPTED:
                            receipt = authority.mark_executing(receipt.action_id)
                        if receipt.status != ActionStatus.EXECUTING:
                            gate_error = receipt.reason
                    except Exception:
                        gate_error = 'ir_authorization_failed'
                if gate_error is None:
                    self._ir_last_fire[key] = now
        # Logging acquires _process_lock too: never call it while holding that lock.
        if gate_error is not None:
            if remote_ir is not None and gate_error == 'send_window_expired' and grant.get('action_id'):
                remote_ir.report_result(grant['action_id'], 'failed', 'send_window_expired')
            self.add_emit_log(identified_user, matched_prompt, False, error=gate_error)
            result = {'type': 'IR', 'success': False, 'error': gate_error}
            if receipt is not None:
                result['action_id'] = receipt.action_id
            return result
        if suppress:
            self.log(f"[??] ??????: {identified_user}?{matched_prompt}?"
                     f"({now - last:.1f}s ???)")
            return {"type": "IR", "success": None, "debounced": True}
        # Recheck immediately before the physical call; no network refresh/retry.
        if remote_ir is not None and time.monotonic() >= send_deadline:
            remote_ir.report_result(grant['action_id'], 'failed', 'send_window_expired')
            self.add_emit_log(identified_user, matched_prompt, False, error='send_window_expired')
            return {'type': 'IR', 'success': False, 'error': 'send_window_expired'}
        try:
            success, msg = self._serial_manager.send_hex(ir_code)
        except Exception:
            if remote_ir is not None:
                remote_ir.report_result(grant['action_id'], 'unknown', 'serial_exception')
            elif authority is not None:
                authority.mark_unknown(receipt.action_id, reason='serial_exception')
            else:
                raise
            self.add_emit_log(identified_user, matched_prompt, False, error='serial_exception')
            return {'type': 'IR', 'success': False, 'error': 'serial_exception'}
        if remote_ir is not None or authority is not None:
            uncertain = any(word in str(msg).lower() for word in
                            ('partial', 'incomplete', 'timeout', 'timed out', 'unknown',
                             '??', '??', '??'))
            outcome = 'unknown' if uncertain else ('completed' if success else 'failed')
            if remote_ir is not None:
                remote_ir.report_result(grant['action_id'], outcome, '' if outcome == 'completed' else msg)
            elif outcome == 'unknown':
                authority.mark_unknown(receipt.action_id, reason=msg)
            elif outcome == 'completed':
                authority.mark_completed(receipt.action_id)
            else:
                authority.mark_failed(receipt.action_id, reason=msg)
            if uncertain:
                success = False
        ir_bytes = len(ir_code.replace(" ", "")) // 2
        self.add_emit_log(identified_user, matched_prompt, success, ir_bytes=ir_bytes)
        if success:
            return {"type": "IR", "success": True, "bytes": ir_bytes}
        return {"type": "IR", "success": False, "error": msg}

    def _all_bound_prompts(self):
        """全部用户绑定的去重提示词列表 (KWS 关键词来源)。
        30s TTL 缓存: 流式字幕每条增量都会调用, 不缓存则每秒数十次 DB 读;
        提示词/用户变更时由 invalidate_prompt_cache 一并失效。"""
        now = time.time()
        if self._all_bound_cache and now - self._all_bound_cache_ts < 30:
            return self._all_bound_cache
        from app import storage
        prompts = set()
        for user in storage.get_users():
            prompts.update(storage.get_prompts(user))
        self._all_bound_cache = sorted(prompts)
        self._all_bound_cache_ts = now
        return self._all_bound_cache

    def _prompt_exclusive_to(self, prompt_text, username):
        """提示词是否仅绑定在 username 名下 (他人也绑了同一提示词则 False)。"""
        try:
            from app import storage
            for u in storage.get_users():
                if u != username and prompt_text in storage.get_prompts(u):
                    return False
        except Exception:
            return False
        return True

    def _execute_kws_hit(self, prompt_text, source='KWS', audio=None, capture_meta=None):
        """Use only fresh audio identity for prompt TV2 actions.

        An exclusive prompt does not prove speaker identity. Unknown identity
        leaves execution to the full recognition pipeline; never reuse a prior user.
        """
        if isinstance(prompt_text, (list, tuple)):
            for item in prompt_text:
                if isinstance(item, str):
                    self._execute_kws_hit(item, source=source, audio=audio, capture_meta=capture_meta)
            return
        if not isinstance(prompt_text, str) or not prompt_text:
            return
        score, raw_scores = 0.0, {}
        user = None
        track_id = capture_meta.get("track_id") if isinstance(capture_meta, dict) else None
        track_candidates = tuple(capture_meta.get("candidate_users") or ()) if isinstance(capture_meta, dict) else ()
        track_verify = bool(capture_meta.get("verify_voiceprint", False)) if isinstance(capture_meta, dict) else False
        if isinstance(capture_meta, dict) and capture_meta.get("track_persisted") is not None:
            active, live_cands, live_verify = self._live_track_policy(
                track_id, track_candidates, track_verify,
                persisted=bool(capture_meta.get("track_persisted")),
                adapter=capture_meta.get("adapter"),
            )
            if not active:
                self.log(f"[{source}] 轨 {track_id} 已停用或删除，拦截执行")
                return
            track_candidates = tuple(live_cands)
            track_verify = live_verify
        if len(track_candidates) == 1 and not track_verify:
            um = getattr(self, '_user_manager', None)
            if um is not None and track_candidates[0] not in um.get_users():
                self.log(f"[{source}] 直通绑定用户「{track_candidates[0]}」不存在，已拦截")
                return
            user = track_candidates[0]
            self.log(f"[{source}] 物理轨直通归属 → {user}")
        elif audio is not None and len(audio) >= 8000:  # >=0.5s 才够声纹
            user = self._identify_from_audio(audio, candidate_users=track_candidates or None)
            if isinstance(user, tuple):
                user, score, raw_scores = user
            if user:
                self.log(f"[{source}] 就地声纹识别 → {user}")
        if user is None:
            self.log(f"[{source}] 命中「{prompt_text}」, 无法归属说话人, 交由常规管线")
            return
        # 用该用户的绑定做一次模糊校验 (旁路文本可能与口令有轻微出入)
        matched = self._match_user_prompts(user, prompt_text)
        if not matched:
            return
        self._trigger_tv2_for_prompt(user, matched, capture_meta=capture_meta,
                                     score=score, raw_scores=raw_scores, source=source)

    def _identify_from_audio(self, audio_np, candidate_users=None):
        """就地声纹识别 (旁路命中时归属说话人)。成功时更新会话平滑状态。
        返回 (用户名, 分数, 原始分数) 或 None; 任何失败只返回 None, 不抛出。"""
        try:
            if not self._vp_manager or self._vp_manager._manual_unloaded:
                return None
            if not self._vp_manager.loaded:
                self._vp_manager.load_model()
            max_val = float(np.nanmax(np.abs(audio_np))) if audio_np.size else 0.0
            if not np.isfinite(max_val) or max_val <= 0:
                return None
            norm = audio_np / max_val * AUDIO_NORMALIZE_PEAK
            tensor = torch.from_numpy(norm).float().unsqueeze(0)
            # 声纹提取提交 executor: 与常规路径的 _vp_job 排队共享 GPU,
            # 避免调用线程直接在 voiceprint RLock 上硬等一次 GPU 推理
            embedding, _vpr_ms = self._executor.submit(self._vp_job, tensor).result(timeout=10)
            if embedding is None:
                return None
            # identify_speaker 的契约是返回 (user|None, score) 元组 —— 必须解包,
            # 否则元组被当作用户名污染 _last_speaker 并在 DB 绑定处崩掉整条旁路
            vp_kwargs = {"candidate_users": candidate_users} if candidate_users else {}
            user, score, raw_scores = self._vp_manager.identify_speaker(
                embedding, threshold=self.similarity_threshold, return_scores=True,
                utterance_s=len(audio_np) / TARGET_SAMPLE_RATE, **vp_kwargs)
            if user:
                now = time.time()
                if user == self._last_speaker:
                    self._speaker_streak += 1
                else:
                    self._speaker_streak = 1
                self._last_speaker = user
                self._speaker_last_ts = now
            return user, score, raw_scores
        except Exception as e:
            logger.warning(f"on-demand speaker ID failed: {e}")
            return None

    def _match_live_prompt(self, live_text):
        """流式字幕的即时口令检出: 提示词完整出现在增量文本中才算命中
        (包含式, 不做模糊阈值 —— 句子只说了一半时模糊分不可靠)。
        匹配面覆盖全部用户的绑定: 按"最近说话人"收窄会漏掉其他用户绑定
        的口令; 归属由 _execute_kws_hit 按本次音频声纹判定。
        返回命中的提示词, 未命中返回 None。"""
        prompts_n = [(p, _t_normalize(p)) for p in self._all_bound_prompts()]
        if not prompts_n:
            return None
        text_n = _t_normalize(live_text)
        for prompt, prompt_n in prompts_n:
            if prompt_n and prompt_n in text_n:
                idx = text_n.index(prompt_n)
                if idx > 0 and _t_negation(text_n[:idx]):
                    continue  # "别看大屏幕" 之类否定前置, 不触发
                return prompt
        return None

    def _run_timeline_anchor(self, text, utterance_id, capture_meta):
        pm = self._presentation_manager
        try:
            matched, seg = pm.handle_text(text, commit=False)
        except Exception:
            logger.exception("Presentation match failed")
            return None
        if not matched or seg is None:
            return None
        if seg.get("dry_run"):
            self.log(f"[排练] 段落命中(不跳转): 第{seg['page']}页"
                     f"第{seg.get('click', 0)}步 「{seg['anchor'][:12]}…」")
            return seg, {"type": "PPT", "success": True, "page": seg["page"], "dry_run": True}
        if not pm.can_commit_hit(seg["position"], seg):
            return None
        success, msg = self._ppt_goto(seg["page"], seg.get("click", 0), source="auto",
                                     utterance_id=utterance_id, capture_meta=capture_meta)
        self._update_timeline_from_receipt(seg, success)
        self.log(f"[演示] 段落跳转: 第{seg['page']}页第{seg.get('click', 0)}步 ({'OK' if success else msg})")
        self.add_emit_log(seg.get("username", ""), f"[PPT] 演示·{seg['anchor'][:12]}…",
                          success, ir_bytes=seg["page"], error=None if success else msg)
        action = {"type": "PPT", "success": success, "page": seg["page"], "click": seg.get("click", 0)}
        if not success:
            action["error"] = msg
        return seg, action

    def _update_timeline_from_receipt(self, segment, success):
        pm = self._presentation_manager
        router = getattr(self, '_presentation_router', None)
        if success:
            receipt = getattr(router, '_last_receipt', None)
            observed = receipt.get("observed_state") if isinstance(receipt, dict) else None
            pm.commit_hit(segment["position"], segment, observation=observed)
        elif getattr(router, 'is_remote', False):
            try:
                pm.sync_from_observation(router.get_status())
            except Exception:
                logger.debug("Presentation observation sync failed", exc_info=True)

    def _identify_and_execute(self, text, embedding, prep_ms=None, utterance_s=None, capture_meta=None,
                              *, voiceprint_future=None, asr_ms=None, recognition_started=None):
        """台词跟页和声纹口令共享音频，分别判定是否执行。"""
        from uuid import uuid4
        utterance_id = uuid4().hex
        if capture_meta is None:
            ended_at = time.monotonic()
            capture_meta = {"audio_id": uuid4().hex, "started_at": max(0.0, ended_at - (utterance_s or 0.0)),
                            "ended_at": ended_at}
        identified_user, speaker_score, raw_scores = None, 0.0, {}
        track_id = capture_meta.get("track_id") if isinstance(capture_meta, dict) else None
        track_candidates = tuple(capture_meta.get("candidate_users") or ()) if isinstance(capture_meta, dict) else ()
        track_verify = bool(capture_meta.get("verify_voiceprint", False)) if isinstance(capture_meta, dict) else False
        track_persisted = capture_meta.get("track_persisted")
        if track_persisted is not None:
            active, live_cands, live_verify = self._live_track_policy(
                track_id, track_candidates, track_verify,
                persisted=bool(track_persisted),
                adapter=capture_meta.get("adapter"),
            )
            if not active:
                if voiceprint_future is not None:
                    voiceprint_future.cancel()
                self.log(f"[多轨] 轨 {track_id} 已停用或删除，拦截执行")
                return {"status": "ignored", "reason": "track_disabled_or_deleted"}
            track_candidates = tuple(live_cands)
            track_verify = live_verify
        pinned_direct = len(track_candidates) == 1 and not track_verify
        pm = getattr(self, '_presentation_manager', None)
        pm_active = bool(pm and pm.active)
        ppt_available = bool(self._ppt_manager or getattr(getattr(self, '_presentation_router', None), 'is_remote', False))
        has_text = bool(text and text.strip())
        if has_text and pm is not None and pm.rehearsing:
            pm.record_utterance(text)
        timeline_seg, timeline_action = None, None
        if has_text and pm_active and ppt_available:
            anchor = self._run_timeline_anchor(text, utterance_id, capture_meta)
            if anchor:
                timeline_seg, timeline_action = anchor

        vpr_ms = 0.0
        if voiceprint_future is not None:
            try:
                embedding, vpr_ms = voiceprint_future.result(timeout=10)
            except Exception as e:
                logger.error(f"Voiceprint timeout: {e}")
                voiceprint_future.cancel()
        if asr_ms is not None:
            self.log(f"[{text}(asr{asr_ms:.0f}ms+vpr{vpr_ms:.0f}ms)]")
        if recognition_started is not None:
            prep_ms = (time.perf_counter() - recognition_started) * 1000
        if track_persisted is not None and (voiceprint_future is not None or timeline_action):
            active, live_cands, track_verify = self._live_track_policy(
                track_id, track_candidates, track_verify, persisted=bool(track_persisted),
                adapter=capture_meta.get("adapter"),
            )
            if not active:
                self.log(f"[多轨] 轨 {track_id} 已停用或删除，拦截后续口令")
                if not timeline_action:
                    return {"status": "ignored", "reason": "track_disabled_or_deleted"}
                status = "executed" if timeline_action["success"] and not timeline_action.get("dry_run") else "processed"
                self.add_transcript(text, timeline_seg["anchor"], status=status, actions=[timeline_action])
                return {"status": status, "text": text, "actions": [timeline_action]}
            track_candidates = tuple(live_cands)
            pinned_direct = len(track_candidates) == 1 and not track_verify

        t0 = time.perf_counter()
        tracker = getattr(self, '_speaker_tracker', None)
        if pinned_direct:
            um = getattr(self, '_user_manager', None)
            if um is not None and track_candidates[0] not in um.get_users():
                self.log(f"[多轨] 直通绑定用户「{track_candidates[0]}」不存在，已拦截")
                return {"status": "ignored", "reason": "pinned_user_not_found"}
            identified_user, speaker_score = track_candidates[0], 1.0
            raw_scores = {identified_user: 1.0}
            if tracker is not None:
                try:
                    evidence = IdentityEvidence(
                        **{k: capture_meta[k] for k in ("audio_id", "started_at", "ended_at")},
                        candidate_user=identified_user, top1_score=1.0, top2_score=0.0, margin=1.0,
                        model_name=f"track_pinned:{track_id or 'default'}",
                        source=EvidenceSource.TRACK_PINNED, track_id=track_id)
                    decision = tracker.ingest(evidence)
                    callback = getattr(self, '_on_speaker_decision', None)
                    cb_res = None
                    if callback is not None:
                        import inspect
                        try:
                            inspect.signature(callback).bind(evidence, decision, frozen_fence=None)
                        except TypeError:
                            cb_res = callback(evidence, decision)
                        else:
                            cb_res = callback(evidence, decision, frozen_fence=capture_meta.get('fence'))
                    if callback is not None:
                        self._log_tv2_decision(evidence, decision, cb_res)
                except Exception:
                    logger.warning("Speaker evidence consumer failed")
        elif embedding is not None and self._vp_manager is not None:
            vp_kwargs = {"candidate_users": track_candidates} if track_candidates else {}
            identified_user, speaker_score, raw_scores = self._vp_manager.identify_speaker(
                embedding, threshold=self.similarity_threshold, return_scores=True,
                utterance_s=utterance_s, **vp_kwargs)
            if tracker is not None:
                try:
                    ranked = sorted(raw_scores.items(), key=lambda item: item[1], reverse=True)
                    candidate = identified_user
                    score = speaker_score if identified_user else (ranked[0][1] if ranked else 0.0)
                    runner = max((v for u, v in ranked if u != identified_user), default=0.0) if identified_user else (ranked[1][1] if len(ranked) > 1 else 0.0)
                    if not identified_user and ranked and score < self.similarity_threshold:
                        candidate = ranked[0][0]
                    evidence = IdentityEvidence(**{k: capture_meta[k] for k in ("audio_id", "started_at", "ended_at")}, candidate_user=candidate,
                        top1_score=score, top2_score=runner, margin=score - runner,
                        model_name=getattr(self._vp_manager, 'current_model', ''),
                        source=EvidenceSource.VOICEPRINT, track_id=track_id)
                    decision = tracker.ingest(evidence)
                    callback = getattr(self, '_on_speaker_decision', None)
                    cb_res = None
                    if callback is not None:
                        import inspect
                        try:
                            inspect.signature(callback).bind(evidence, decision, frozen_fence=None)
                        except TypeError:
                            cb_res = callback(evidence, decision)
                        else:
                            cb_res = callback(evidence, decision, frozen_fence=capture_meta.get('fence'))
                    if callback is not None:
                        self._log_tv2_decision(evidence, decision, cb_res)
                except Exception:
                    logger.warning("Speaker evidence consumer failed")
        t_id = (time.perf_counter() - t0) * 1000
        if not has_text:
            self.log("No valid speech content")
            return {"status": "processed", "text": ""}
        result = {"status": "processed", "text": text, "speaker_score": speaker_score, "actions": []}
        timeline_prompt = timeline_seg["anchor"] if timeline_seg else None
        if timeline_action:
            result["actions"].append(timeline_action)
            if timeline_action["success"]:
                result["matched_prompt"] = timeline_prompt
                if not timeline_action.get("dry_run"):
                    result["status"] = "executed"

        if embedding is None and not pinned_direct:
            self.log("Voiceprint extraction failed")
            self.add_transcript(text, timeline_prompt, status=result["status"], actions=result["actions"])
            return result

        if not identified_user and speaker_score < self.similarity_threshold:
            # A3: 边际救回 —— 仅限"绝对阈值判定失败"的情形。
            # 若最高分已达绝对阈值但被 AS-Norm 相对门拒绝(与次高几乎并列),
            # 归属本身存疑, 此时次高分的提示词命中不可作为放行依据。
            identified_user = self._rescue_speaker(text, raw_scores, self.similarity_threshold)

        if not identified_user:
            # 会话平滑: 演示模式下连续同一说话人的上下文内, 阈值下方小裕度接续
            identified_user = self._session_smooth_speaker(raw_scores)

        if not identified_user:
            # top2 带用户名与分差: 声纹贴近的用户对互相打架时一眼可辨
            ranked = sorted(raw_scores.items(), key=lambda kv: kv[1], reverse=True)
            top2 = ', '.join(f'{u}:{s:.3f}' for u, s in ranked[:2])
            self.log(f"Speaker not identified (threshold: {self.similarity_threshold}, "
                     f"top2: {top2})")
            self.add_transcript(text, timeline_prompt, status=result["status"], actions=result["actions"])
            return result

        self.log(f"Speaker identified: {identified_user} ({speaker_score:.4f})")
        # 会话平滑状态: 连续同一说话人累计 streak (跨用户/超时重置)
        now = time.time()
        if identified_user == self._last_speaker and now - self._speaker_last_ts <= SESSION_SMOOTH_GAP_S:
            self._speaker_streak += 1
        else:
            self._speaker_streak = 1
        self._last_speaker = identified_user
        self._speaker_last_ts = now

        matched_prompt = self._match_user_prompts(identified_user, text)

        result["user"] = identified_user

        # Prompt-triggered TV2 switching
        if matched_prompt:
            self.log(f"Prompt matched: '{matched_prompt}'")
            result.setdefault("matched_prompt", matched_prompt)
            action = self._trigger_tv2_for_prompt(identified_user, matched_prompt,
                capture_meta=capture_meta, score=speaker_score, raw_scores=raw_scores, source='ASR')
            result["actions"].append(action)
            if action.get('success'):
                result['status'] = 'executed'
            elif action.get('reason') == 'mode_off' and result['status'] == 'processed':
                result['status'] = 'tv2_off'

        # 脚本模式接管绝对页码，常规绑定仍需已识别的用户。
        if not pm_active and ppt_available:
            from app.managers.ppt_manager import match_ppt_prompt_from_storage
            matcher = self._ppt_manager.match_ppt_prompt if self._ppt_manager else match_ppt_prompt_from_storage
            ppt_prompt, ppt_page, ppt_click = matcher(identified_user, text)
            skip_ppt = bool(matched_prompt) and ppt_prompt != matched_prompt
            if ppt_page and not skip_ppt:
                self.log(f"PPT matched: '{ppt_prompt}' -> page {ppt_page} click {ppt_click}")
                success, msg = self._ppt_goto(ppt_page, ppt_click, source="auto", utterance_id=utterance_id, capture_meta=capture_meta)
                result["actions"].append({"type": "PPT", "success": success, "page": ppt_page})
                self.add_emit_log(identified_user, f"[PPT] {ppt_prompt}", success, ir_bytes=ppt_page)
                if success:
                    result["status"] = "executed"
                    result["ppt_page"] = ppt_page
                if not result.get("matched_prompt"):
                    result["matched_prompt"] = ppt_prompt

        suppress_rel_ppt = bool(
            pm and (
                getattr(pm, 'rehearsing', False)
                or (pm_active and (
                    getattr(pm, 'dry_run', False)
                    or getattr(pm, '_voice_paused', False)
                    or not self._relative_ppt_enabled_during_timeline()
                ))
            )
        )
        if (not result["actions"] and not matched_prompt and not suppress_rel_ppt
                and ppt_available):
            rel_cmd = self._match_relative_ppt_command(text)
            if rel_cmd in ('next', 'prev'):
                success, msg = self._ppt_step(rel_cmd, source="auto", utterance_id=utterance_id,
                                              capture_meta=capture_meta)
                if success and self._presentation_manager and self._presentation_manager.active:
                    router = getattr(self, '_presentation_router', None)
                    if callable(getattr(router, 'get_status', None)):
                        try:
                            self._presentation_manager.sync_from_observation(router.get_status())
                        except Exception:
                            logger.warning("Presentation observation sync failed")
                self.log(f"[PPT] 声纹翻页 ({identified_user}): {rel_cmd} ({'OK' if success else msg})")
                self.add_emit_log(identified_user, f"[PPT] {rel_cmd}", success)
                result["actions"].append({"type": "PPT", "action": rel_cmd, "success": success})
                if success:
                    result["status"] = "executed"
                    result["matched_prompt"] = rel_cmd

        if (matched_prompt and result['status'] == 'processed'
                and all(a.get('reason') == 'unbound_or_disabled' for a in result['actions'])):
            result['status'] = 'no_binding' 

        if prep_ms is not None:
            self.log(f"Total: {prep_ms:.0f}ms + Identify{t_id:.0f}ms | {identified_user} ({speaker_score:.4f})")
        self.add_transcript(text, timeline_prompt or matched_prompt, user=identified_user,
                            status=result["status"], actions=result["actions"])
        return result

    def _trigger_tv2_for_prompt(self, username, matched_prompt, *, capture_meta=None,
                                score=0.0, raw_scores=None, source='ASR'):
        controller = getattr(self, '_speaker_video_controller', None)
        if controller is None:
            out = {'action': 'noop', 'reason': 'unbound_or_disabled'}
        else:
            meta = capture_meta or {}
            runner = max((v for u, v in (raw_scores or {}).items() if u != username), default=0.0)
            audio_id = meta.get('audio_id') or uuid4().hex
            ended_at = meta['ended_at'] if meta.get('ended_at') is not None else time.monotonic()
            out = controller.trigger_prompt_switch(username, matched_prompt,
                audio_id=audio_id, ended_at=ended_at,
                top1_score=score, top2_score=runner, frozen_fence=meta.get('fence'), source=source)
        action, reason = out.get('action'), out.get('reason', '')
        ok = action in ('completed', 'shadow')
        tag = f"[TV2] {matched_prompt} → {out.get('source_id', '')}"
        if action == 'shadow':
            tag += ' (影子，仅记日志)'
        if action == 'debounced':
            self.log(f"{tag} (重复口令已防抖)")
        else:
            message = {'mode_off': 'TV2 自动切屏已关闭',
                       'unbound_or_disabled': '未绑定 TV2 视频源'}.get(reason, reason or action)
            self.log(f"{tag} ({message})")
            self.add_emit_log(username, tag, ok, error=None if ok else message)
        return {'type': 'TV2', **out, 'success': ok}

    def _log_tv2_decision(self, evidence, decision, cb_res):
        """将 TV2 声纹追踪状态与切屏结果写入系统日志及动作记录栏，便于现场排障。"""
        try:
            mode = cb_res.get('mode') if isinstance(cb_res, dict) else None
            if mode == 'off':
                return
            action = cb_res.get('action') if isinstance(cb_res, dict) else None
            src = cb_res.get('source_id', '') if isinstance(cb_res, dict) else ''
            reason = (cb_res.get('reason') if isinstance(cb_res, dict) else None) or decision.reason
            if action in ('completed', 'shadow', 'rejected', 'failed', 'unknown', 'director_unreachable'):
                ok = action in ('completed', 'shadow')
                tag = f"[TV2] 切到 {src or '?'}" + (' (影子)' if action == 'shadow' else '')
                err = None if ok else (reason or action)
                self.add_emit_log(decision.current_speaker or evidence.candidate_user or '', tag, ok, error=err)
                self.log(f"[TV2] {action}: {decision.current_speaker or evidence.candidate_user} -> {src} ({reason})")
            elif decision.reason not in ('confirmed_maintained', 'no_candidate'):
                self.log(
                    f"[TV2] 声纹追踪: {evidence.candidate_user or '-'} "
                    f"score={evidence.top1_score:.2f} margin={evidence.effective_margin:.2f} -> {decision.reason}"
                )
        except Exception:
            pass

    def _rescue_speaker(self, text, raw_scores, threshold):
        """A3: marginal-score rescue. Accept a speaker whose best raw cosine
        landed just below the absolute threshold ONLY when the utterance
        strongly matches (exact / substring — no fuzzy) a prompt that is
        bound to that user alone. Prompts shared with other users cannot
        attribute attribution and never rescue; the AS-Norm relative gate
        is not overridden by this path (confusable near-ties stay rejected).
        """
        if not text or not raw_scores:
            return None
        text_n = _t_normalize(text)
        if not text_n:
            return None
        candidates = sorted(
            (u for u, s in raw_scores.items()
             if threshold - SPEAKER_RESCUE_MARGIN <= s < threshold),
            key=lambda u: raw_scores[u], reverse=True)
        for user in candidates:
            for prompt, prompt_n, _chars, _pinyin in self._get_cached_prompts(user):
                if not prompt_n or not (text_n == prompt_n or prompt_n in text_n):
                    continue
                # 唯一性: 提示词同时属于其他注册用户时无法定归属
                other_prompt_ns = set()
                for other in raw_scores:
                    if other == user:
                        continue
                    for _p, opn, _oc, _opy in self._get_cached_prompts(other):
                        if opn:
                            other_prompt_ns.add(opn)
                if prompt_n in other_prompt_ns:
                    continue
                self.log(f"[Rescue] '{user}' 声纹分 {raw_scores[user]:.3f} "
                         f"(阈值 {threshold:.2f} 下方) 由唯一提示词「{prompt}」命中放行")
                return user
        return None

    def _session_smooth_speaker(self, raw_scores):
        """⑤ 会话平滑 (仅演示模式): 连续同一说话人的语音流中, 单句分数
        因短句/瞬时噪声掉到阈值下方 SESSION_SMOOTH_MARGIN 内时, 由
        "近期连续确认是同一人"的上下文接续。门禁场景不启用。"""
        if not (self._presentation_manager and self._presentation_manager.active):
            return None
        if not raw_scores or self._speaker_streak < SESSION_SMOOTH_MIN_STREAK:
            return None
        if time.time() - self._speaker_last_ts > SESSION_SMOOTH_GAP_S:
            return None
        if not raw_scores:
            return None
        best = max(raw_scores, key=raw_scores.get)
        if best != self._last_speaker:
            return None
        if raw_scores[best] < self.similarity_threshold - SESSION_SMOOTH_MARGIN:
            return None
        self.log(f"[会话平滑] {best} 本句分数 {raw_scores[best]:.3f} 未达阈值 "
                 f"{self.similarity_threshold:.2f}, 由连续语音上下文接续")
        return best

    def _preprocess_audio(self, audio_bytes):
        """Preprocess audio bytes -> 16kHz mono numpy float32 array."""
        try:
            import soundfile as sf
            buf = io.BytesIO(audio_bytes)
            waveform, sr = sf.read(buf, dtype="float32")
            if len(waveform.shape) > 1:
                waveform = waveform.mean(axis=1)
            if sr != TARGET_SAMPLE_RATE:
                import scipy.signal
                gcd = np.gcd(TARGET_SAMPLE_RATE, sr)
                waveform = scipy.signal.resample_poly(waveform, TARGET_SAMPLE_RATE // gcd, sr // gcd)
            return waveform
        except Exception as e:
            logger.error(f"Audio preprocessing error: {e}")
            return None

    def _get_cached_prompts(self, username):
        """Get prompts with pre-normalized forms, refresh every 30s."""
        now = time.time()
        with self._prompt_cache_lock:
            if username in self._prompt_cache and now - self._prompt_cache_ts.get(username, 0) < PROMPT_CACHE_TTL:
                return self._prompt_cache[username]
            gen_at_fetch = self._prompt_cache_gen.get(username, 0)

        # Fetch and normalize outside lock to avoid blocking
        from app import storage
        prompts = storage.get_prompts(username)
        cached = []
        for p in prompts:
            pn = _t_normalize(p)
            cached.append((p, pn, set(pn), _to_pinyin(pn)))

        with self._prompt_cache_lock:
            # M11: 期间若发生失效(代际变化), 丢弃本次快照, 下次重新查库
            if self._prompt_cache_gen.get(username, 0) != gen_at_fetch:
                return cached
            self._prompt_cache[username] = cached
            self._prompt_cache_ts[username] = now

        return cached

    def _match_user_prompts(self, username, text):
        cached = self._get_cached_prompts(username)
        if not cached:
            return None

        text_n = _t_normalize(text)
        text_py = _to_pinyin(text_n)
        best_match, best_ratio = None, 0.0

        for prompt, prompt_n, prompt_chars, prompt_py in cached:
            if text_n == prompt_n:
                return prompt
            if prompt_n in text_n:
                idx = text_n.index(prompt_n)
                if idx > 0 and _t_negation(text_n[:idx]):
                    continue
                return prompt
            if text_n in prompt_n and len(text_n) >= max(2, len(prompt_n) // 2):
                # Allow short text → long prompt only if text covers ≥ half the prompt,
                # otherwise a single-word utterance could match any long prompt.
                return prompt
            ratio = difflib.SequenceMatcher(None, text_n, prompt_n).ratio()
            common = set(text_n) & prompt_chars
            char_ratio = len(common) / max(len(prompt_chars), 1)
            # 拼音路: 同音字错字在字面指标里掉分, 无声调拼音序列基本不变
            py_ratio = 0.0
            if text_py and prompt_py:
                py_ratio = difflib.SequenceMatcher(None, text_py, prompt_py).ratio()
            combined = max(ratio, char_ratio * 0.9, py_ratio * 0.95)
            if combined > best_ratio:
                # 否定前缀防护 (与子串路径同口径): 拼音路会绕过子串路径的
                # 否定检查 ("别开空调啦" 字面 0.675 被拒, 拼音 0.76 却能命中),
                # 按首个对齐块紧前的否定词判定并跳过
                sm = difflib.SequenceMatcher(None, text_n, prompt_n)
                blocks = [b for b in sm.get_matching_blocks() if b.size > 0]
                if blocks and _t_negation(text_n[:blocks[0].a]):
                    continue
                best_ratio = combined
                best_match = prompt

        if best_ratio >= self.fuzzy_match_threshold:
            self.log(f"Fuzzy match: '{best_match}' ({best_ratio:.2f})")
            return best_match
        return None

    def invalidate_prompt_cache(self, username=None):
        """Invalidate prompt cache so next voice command sees fresh prompts."""
        self._all_bound_cache = []   # 全用户绑定列表同步失效
        with self._prompt_cache_lock:
            if username:
                self._prompt_cache.pop(username, None)
                self._prompt_cache_ts.pop(username, None)
                self._prompt_cache_gen[username] = self._prompt_cache_gen.get(username, 0) + 1
            else:
                self._prompt_cache.clear()
                self._prompt_cache_ts.clear()
                for u in self._prompt_cache_gen:
                    self._prompt_cache_gen[u] += 1

    def get_all_prompts_for_highlight(self):
        # L2: 兜底轮询每秒调用, N 用户原为 N 次 DB 读; 60s 缓存
        now = time.time()
        if self._highlight_cache and now - self._highlight_cache_ts < 60:
            return self._highlight_cache
        if not self._user_manager:
            return []
        all_prompts = []
        for user in self._user_manager.get_users():
            details = self._user_manager.get_user_details(user)
            if details:
                all_prompts.extend(details.get('prompts', []))
        self._highlight_cache = list(set(all_prompts))
        self._highlight_cache_ts = now
        return self._highlight_cache

    def invalidate_highlight_cache(self):
        """提示词增删/改名后清高亮缓存 (与 _prompt_cache 的失效纪律对齐)。"""
        self._highlight_cache = []
        self._highlight_cache_ts = 0.0

    def get_gpu_status(self):
        return self._gpu_available

    # --- Server-side audio capture (works when browser is minimized) ---

    def start_server_listen(self):
        """Start capturing audio from the server's microphone."""
        with self._server_lock:
            with self._lifecycle_lock():
                ok, msg = self._do_start_server_listen()
                self._sync_fence_refresher_locked()
        if ok and msg != "Already server-listening":
            # 联动: 录音开起来即自动开演示模式 (PPT 已打开时; 闩内一次性,
            # 可在「PPT绑定」页手动关闭不被反抢)
            self._auto_start_presentation()
        return ok, msg

    def _get_bleed_arbiter(self):
        with self._lifecycle_lock():
            arb = getattr(self, '_bleed_arbiter', None)
            if arb is None:
                from app.audio_tracks import CrossTrackBleedArbiter
                arb = CrossTrackBleedArbiter()
                self._bleed_arbiter = arb
            return arb

    def _has_multiple_enabled_tracks(self) -> bool:
        try:
            from app import storage as _storage
            return sum(1 for t in _storage.list_audio_tracks() if t.get('enabled')) > 1
        except Exception:
            return False

    def _resolve_server_tracks(self, *, return_persisted: bool = False):
        from app import storage as _storage
        from app.audio_tracks import AudioTrackConfig
        try:
            configured = [AudioTrackConfig.from_dict(t) for t in _storage.list_audio_tracks()]
        except Exception:
            configured = []
        server_tracks = [t for t in configured if t.adapter != 'browser']
        if server_tracks:
            # If operator configured server tracks explicitly and disabled all of them,
            # fail closed instead of silently activating an unconfigured default mic.
            enabled = [t for t in server_tracks if t.enabled]
            return (enabled, True) if return_persisted else enabled
        device_idx = None
        try:
            saved = _storage.get_setting('server_audio_device')
            if saved is not None and str(saved) != '':
                device_idx = int(saved)
        except Exception:
            device_idx = None
        fallback = [AudioTrackConfig(
            track_id='default_server_mic',
            label='默认服务器麦克风',
            adapter='sounddevice',
            device_index=device_idx,
            channel_mode='mono',
            candidate_users=(),
            verify_voiceprint=False,
            enabled=True,
        )]
        return (fallback, False) if return_persisted else fallback

    def _resolve_browser_track(self, track_id=None, *, return_persisted: bool = False):
        from app import storage as _storage
        from app.audio_tracks import AudioTrackConfig
        try:
            all_tracks = [AudioTrackConfig.from_dict(t) for t in _storage.list_audio_tracks()]
        except Exception:
            all_tracks = []
        if track_id is not None:
            # Explicit track_id must match an enabled browser track; never silently fall back
            # to a different track (which could inherit another track's pinned_direct identity).
            for t in all_tracks:
                if t.track_id == track_id:
                    found = t if (t.adapter == 'browser' and t.enabled) else None
                    return (found, True) if return_persisted else found
            if track_id == 'browser_default' and not any(t.adapter == 'browser' for t in all_tracks):
                fb = AudioTrackConfig(track_id='browser_default', label='浏览器麦克风', adapter='browser')
                return (fb, False) if return_persisted else fb
            return (None, True) if return_persisted else None
        browser_tracks = [t for t in all_tracks if t.adapter == 'browser']
        if browser_tracks:
            enabled = [t for t in browser_tracks if t.enabled]
            found = enabled[0] if enabled else None
            return (found, True) if return_persisted else found
        fb = AudioTrackConfig(track_id='browser_default', label='浏览器麦克风', adapter='browser')
        return (fb, False) if return_persisted else fb

    def get_audio_track_statuses(self):
        hub = getattr(self, '_audio_hub', None)
        if self._server_listening and hub is not None:
            return hub.get_statuses()
        from app import storage as _storage
        from app.audio_tracks import AudioTrackConfig, TrackRuntimeStatus
        from dataclasses import asdict
        try:
            rows = _storage.list_audio_tracks()
        except Exception:
            rows = []
        statuses = []
        for row in rows:
            cfg = AudioTrackConfig.from_dict(row)
            statuses.append(asdict(TrackRuntimeStatus(
                track_id=cfg.track_id, label=cfg.label, adapter=cfg.adapter,
                routing_mode=cfg.routing_mode, status='stopped')))
        return statuses

    def _live_track_policy(self, track_id, fallback_candidates, fallback_verify, *,
                           persisted: bool = True, adapter: Optional[str] = None):
        """Refresh live candidate_users/verify_voiceprint from SQLite so rename/delete/disable
        takes effect immediately on running hubs and queued/in-flight utterances, even for
        tracks named 'default_server_mic' or 'browser_default'.
        Returns (active: bool, candidate_users: list[str], verify_voiceprint: bool)."""
        if not track_id:
            return True, list(fallback_candidates), bool(fallback_verify)
        try:
            from app import storage as _storage
            row = _storage.get_audio_track(track_id)
            if row is not None:
                # Synthesized fallback tracks never inherit newly created DB rows, and
                # persisted tracks fail closed if disabled or reassigned to a different adapter.
                if not persisted or not row.get('enabled'):
                    return False, [], True
                if adapter is not None and row.get('adapter') != adapter:
                    return False, [], True
                return True, list(row.get('candidate_users') or ()), bool(row.get('verify_voiceprint', False))
            if persisted:
                return False, [], True
            # Synthesized fallback track remains valid only while no persisted tracks exist in its class.
            all_rows = _storage.list_audio_tracks()
            is_browser = (adapter == 'browser') or (track_id == 'browser_default')
            same_class = [r for r in all_rows if (r.get('adapter') == 'browser') == is_browser]
            if same_class:
                return False, [], True
            return True, list(fallback_candidates), bool(fallback_verify)
        except Exception:
            # Fail closed on storage read error.
            return False, [], True

    def _on_track_utterance(self, utt, *, persisted: bool = True):
        active, candidates, verify = self._live_track_policy(
            utt.track_id, utt.candidate_users, utt.verify_voiceprint,
            persisted=persisted, adapter=utt.adapter,
        )
        if not active:
            self.log(f"[多轨] 轨 {utt.track_id} 已停用或删除，忽略本次语音")
            return
        meta = {
            "audio_id": utt.audio_id,
            "started_at": utt.started_at,
            "ended_at": utt.ended_at,
            "track_id": utt.track_id,
            "adapter": utt.adapter,
            "candidate_users": candidates,
            "verify_voiceprint": verify,
            "track_persisted": bool(persisted),
            "snr_db": utt.snr_db,
        }
        self._enqueue_work('segment', (utt.audio, meta))

    def _build_single_track_sidecar(self, *, persisted: bool = True):
        """单轨监听时的 KWS / Paraformer 实时字幕旁路回调 (兼容原体验)。"""
        kws = None
        try:
            from app.kws_sherpa import KwsStream
            bound = self._all_bound_prompts()
            if bound and KwsStream.available():
                kws = KwsStream()
                kws.load(bound)
                self.log(f"[KWS] 口令热词旁路已启用: {bound}")
        except Exception as e:
            logger.warning(f"KWS unavailable: {e}")

        asr_stream = None
        try:
            from app.asr_stream import ParaformerStream
            if ParaformerStream.available():
                asr_stream = ParaformerStream()
                asr_stream.load()
                self.log("[流式] Paraformer 实时字幕旁路已启用 (2pass pass-1)")
        except Exception as e:
            logger.warning(f"ParaformerStream unavailable: {e}")

        if kws is None and asr_stream is None:
            return None, lambda: None

        state = {'live_text': '', 'live_fired': False, 'live_anchored': False, 'asr': asr_stream, 'kws': kws}

        def reset_turn():
            if state['live_text']:
                self._ws_push("live_text", {"text": ""})
            state['live_text'] = ''
            state['live_fired'] = False
            state['live_anchored'] = False
            if state['asr'] is not None:
                try:
                    state['asr'].reset()
                except Exception:
                    pass

        def on_chunk(track_cfg, chunk, speaking, speech_chunks):
            active, candidates, verify = self._live_track_policy(
                track_cfg.track_id, track_cfg.candidate_users, track_cfg.verify_voiceprint,
                persisted=persisted, adapter=track_cfg.adapter,
            )
            if not active:
                return
            track_meta = {
                "track_id": track_cfg.track_id,
                "adapter": track_cfg.adapter,
                "candidate_users": candidates,
                "verify_voiceprint": verify,
                "track_persisted": bool(persisted),
            }
            if state['kws'] is not None:
                try:
                    for hit_prompt in state['kws'].feed(chunk):
                        snap = np.concatenate(speech_chunks) if speaking and speech_chunks else None
                        self._enqueue_work('kws', (hit_prompt, 'KWS', snap, track_meta))
                except Exception as e:
                    logger.warning(f"KWS feed failed: {e}")
                    state['kws'] = None
            if state['asr'] is not None:
                try:
                    delta = state['asr'].feed(chunk)
                    if delta:
                        state['live_text'] += delta
                        self._ws_push("live_text", {"text": state['live_text'], "track_id": track_cfg.track_id})
                        if not state['live_fired']:
                            hit = self._match_live_prompt(state['live_text'])
                            if hit:
                                state['live_fired'] = True
                                snap = np.concatenate(speech_chunks) if speaking and speech_chunks else None
                                self._enqueue_work('kws', (hit, '流式', snap, track_meta))
                        if not state['live_anchored'] and self._presentation_manager is not None:
                            try:
                                seg = self._presentation_manager.handle_live_text(
                                    state['live_text'], username=None, commit=False)
                                if seg:
                                    state['live_anchored'] = True
                                    from uuid import uuid4
                                    from app.control import ControlTarget
                                    meta = {**track_meta, 'utterance_id': uuid4().hex}
                                    router = getattr(self, '_presentation_router', None)
                                    authority = getattr(router, 'authority', None)
                                    if authority is not None:
                                        epoch, generation, issued = authority.capture_auto_fence(ControlTarget.PRESENTATION)
                                        meta.update(boot_epoch=epoch, expected_generation=generation,
                                                    issued_monotonic=issued)
                                    self._enqueue_work('anchor', (seg, meta))
                            except Exception as e:
                                logger.warning(f"live anchor error: {e}")
                except Exception as e:
                    logger.warning(f"ParaformerStream feed failed: {e}")
                    state['asr'] = None

        return on_chunk, reset_turn

    def _presentation_turn_taking(self):
        manager = getattr(self, '_presentation_manager', None)
        return bool(manager and manager.active)

    def _do_start_server_listen(self):
        from app import storage as _storage
        from app.audio_tracks import DEFAULT_TRACK_ADAPTER_REGISTRY, MultiTrackAudioHub

        if self._server_listening:
            return True, "Already server-listening"

        tracks, server_persisted = self._resolve_server_tracks(return_persisted=True)
        registry = getattr(self, '_track_adapter_registry', None) or DEFAULT_TRACK_ADAPTER_REGISTRY
        if any(t.adapter == 'sounddevice' for t in tracks) and registry is DEFAULT_TRACK_ADAPTER_REGISTRY:
            from app.audio_tracks import sounddevice_available
            if not sounddevice_available():
                return False, "sounddevice not installed. Run: pip install sounddevice"

        if not self._model_loaded.get(self.current_model):
            if self._manual_unloaded:
                self.log("注意：ASR 模型处于手动卸载状态，识别将被跳过（点击「装载」恢复）")
            else:
                self.load_asr_model()

        self._server_listening = True
        self._audio_buffer.clear()
        self._server_volume = 0

        # 先启动 dispatcher 线程，确保多轨采集首句入队时队列已就绪
        self._dispatch_gen += 1
        gen = self._dispatch_gen
        self._segment_queue = queue.Queue(maxsize=16)
        self._dispatch_thread = threading.Thread(
            target=self._segment_dispatcher_loop, args=(self._segment_queue, gen),
            daemon=True)
        self._dispatch_thread.start()

        on_live_chunk, reset_live = (
            self._build_single_track_sidecar(persisted=server_persisted)
            if len(tracks) == 1 else (None, lambda: None)
        )

        def handle_utterance(utt):
            reset_live()
            self._on_track_utterance(utt, persisted=server_persisted)

        hub = MultiTrackAudioHub(
            registry=registry,
            bleed_arbiter=self._get_bleed_arbiter(),
            bleed_config_provider=_storage.get_multi_track_bleed_config,
            on_utterance=handle_utterance,
            on_live_chunk=on_live_chunk,
            on_log=self.log,
            max_duration_s=VAD_MAX_SPEECH_MS / 1000.0,
            peer_active_provider=lambda: bool(getattr(self, 'browser_listening', False)),
            turn_taking_provider=self._presentation_turn_taking,
        )
        ok, msg = hub.start(tracks)
        if not ok:
            self._server_listening = False
            self._dispatch_gen += 1
            if self._dispatch_thread:
                self._dispatch_thread.join(timeout=5)
                self._dispatch_thread = None
            return False, f"Mic open failed: {msg}"

        self._audio_hub = hub
        track_desc = ", ".join(f"{t.track_id}({t.routing_mode})" for t in tracks)
        self.log(f"开放式多轨监听已启动 [{len(tracks)} 轨]: {track_desc}")
        return True, "Server listening started"

    def stop_server_listen(self):
        """Stop server-side audio capture."""
        with self._server_lock:
            with self._lifecycle_lock():
                self._server_listening = False
                self._sync_fence_refresher_locked()
            with self._pres_auto_lock:
                self._pres_auto_latch = False  # 监听会话结束: 演示联动闩复位, 再开录音重新联动
            self._dispatch_gen += 1  # 作废当代 dispatcher: join 超时残留的旧线程自退
            hub = getattr(self, '_audio_hub', None)
            if hub is not None:
                try:
                    hub.stop()
                except Exception:
                    pass
                self._audio_hub = None
            if self._server_stream:
                try:
                    self._server_stream.stop()
                    self._server_stream.close()
                except Exception:
                    pass
                self._server_stream = None
            if self._server_thread:
                # M4: 单轮处理(ASR 15s+VP 10s 超时)最长约 25s，join 需覆盖
                self._server_thread.join(timeout=30)
                self._server_thread = None
            if self._dispatch_thread:
                # 收尾段已入队, 等 dispatcher 排空再返回 (同样覆盖 25s 上限);
                # 排空条件: listening=False 且队列空, 无残留任务泄漏
                self._dispatch_thread.join(timeout=30)
                self._dispatch_thread = None
            self._server_volume = 0
        self.log("Server-side listening stopped")
        return True, "Server listening stopped"

    def get_server_volume(self):
        if not self._server_listening:
            return 0
        hub = getattr(self, '_audio_hub', None)
        if hub is not None:
            return hub.get_aggregate_volume()
        return self._server_volume

    def _audio_callback(self, indata, frames, time_info, status):
        with self._buffer_lock:
            # Limit buffer size to prevent memory overflow (max ~3 seconds of audio)
            MAX_BUFFER_CHUNKS = 100  # 100 chunks × 30ms = 3 seconds
            if len(self._audio_buffer) >= MAX_BUFFER_CHUNKS:
                # Drop oldest chunks
                self._audio_buffer = self._audio_buffer[-MAX_BUFFER_CHUNKS//2:]
                logger.warning("Audio buffer overflow, dropping old chunks")

            self._audio_buffer.append(indata.copy())
            rms = np.sqrt(np.mean(indata ** 2))
            raw = min(100, int(rms * 1500))
            self._server_volume = int(self._server_volume * 0.5 + raw * 0.5)
        self._audio_event.set()

    def _server_listen_loop(self):
        """Server capture entry: FSMN-VAD streaming endpointing when the model
        is present, otherwise the legacy energy+Silero two-stage loop."""
        vad = None
        try:
            from app.vad_fsmn import FsmnVadStream
            if FsmnVadStream.available():
                cand = FsmnVadStream()
                cand.load()
                vad = cand
        except Exception as e:
            logger.warning(f"FSMN-VAD unavailable: {e}")
        if vad is None:
            self.log("断句引擎: 能量+Silero 两段式 (FSMN-VAD 模型缺失或加载失败)")
            return self._server_listen_loop_silero()
        self.log(f"断句引擎: FSMN-VAD 流式 (句尾静音 {FSMN_VAD_END_SILENCE_MS}ms, "
                 f"块长 {FSMN_VAD_CHUNK_MS}ms)")

        # KWS 口令热词旁路: 连续语流中直接检出提示词, 不依赖断句与 ASR
        kws = None
        try:
            from app.kws_sherpa import KwsStream
            bound = self._all_bound_prompts()
            if bound and KwsStream.available():
                kws = KwsStream()
                kws.load(bound)
                self.log(f"[KWS] 口令热词旁路已启用: {bound}")
            elif not bound:
                self.log("[KWS] 无绑定提示词, 热词旁路未启用")
        except Exception as e:
            logger.warning(f"KWS unavailable: {e}")
            self.log(f"[KWS] 热词旁路未启用 ({e})")

        # 2pass pass-1: 流式 Paraformer 实时字幕旁路 (CPU); 段尾 SenseVoice 仍为最终文本
        asr_stream = None
        try:
            from app.asr_stream import ParaformerStream
            if ParaformerStream.available():
                asr_stream = ParaformerStream()
                asr_stream.load()
                self.log("[流式] Paraformer 实时字幕旁路已启用 (2pass pass-1)")
        except Exception as e:
            logger.warning(f"ParaformerStream unavailable: {e}")
            self.log(f"[流式] 实时字幕旁路未启用 ({e})")
        return self._server_listen_loop_fsmn(vad, kws, asr_stream)

    def _server_listen_loop_fsmn(self, vad, kws=None, asr_stream=None):
        """FSMN-VAD 流式断句: 模型帧级给出句首/句尾事件, 取代手写两段式判定。
        kws (可选): 口令热词旁路, 与断句并行消费同一音频流。
        asr_stream (可选): 流式 Paraformer 实时字幕旁路 (2pass pass-1)。"""
        chunk_samples = vad.chunk_samples
        PRE_SPEECH_MAX = 20      # 句前音频环 ~2s (100ms 块 × 20), 防起音被削
        SPEECH_TAIL_SAMPLES = int(0.12 * TARGET_SAMPLE_RATE)  # 句尾保留少量余量
        MAX_DURATION_S = VAD_MAX_SPEECH_MS / 1000.0  # 与浏览器通道一致(8s)

        pre_speech_chunks = []   # 说话前的近端音频环
        speech_chunks = []       # 当前句已积累音频
        pending = np.zeros(0, dtype=np.float32)
        speaking = False
        live_text = ''           # 流式字幕: 当前句累计文本, 句尾清空交由 pass-2 转正
        live_fired = False       # 当前句流式文本是否已触发过口令 (防重复打日志/重复进发射链)
        live_anchored = False    # 当前句流式锚点是否已跳过页 (演示模式先行跳转)

        while self._server_listening:
            self._audio_event.wait(timeout=0.03)
            self._audio_event.clear()
            with self._buffer_lock:
                if not self._audio_buffer:
                    continue
                chunks = list(self._audio_buffer)
                self._audio_buffer.clear()
            audio = np.concatenate(chunks).flatten()
            pending = np.concatenate([pending, audio])

            while len(pending) >= chunk_samples:
                chunk = pending[:chunk_samples]
                pending = pending[chunk_samples:]

                if speaking:
                    speech_chunks.append(chunk)
                else:
                    pre_speech_chunks.append(chunk)
                    if len(pre_speech_chunks) > PRE_SPEECH_MAX:
                        pre_speech_chunks.pop(0)

                try:
                    events = vad.feed(chunk)
                except Exception as e:
                    logger.warning(f"FSMN-VAD feed failed: {e}")
                    self.log("FSMN-VAD 流式异常, 本次监听回退两段式断句")
                    if speaking and speech_chunks:
                        self._enqueue_work('segment', np.concatenate(speech_chunks))
                    return self._server_listen_loop_silero()

                if kws is not None:
                    try:
                        for hit_prompt in kws.feed(chunk):
                            snap = np.concatenate(speech_chunks) if speaking and speech_chunks else None
                            self._enqueue_work('kws', (hit_prompt, 'KWS', snap))
                    except Exception as e:
                        logger.warning(f"KWS feed failed: {e}")
                        self.log("[KWS] 流式异常, 本次监听停用热词旁路")
                        kws = None

                if asr_stream is not None:
                    try:
                        delta = asr_stream.feed(chunk)
                        if delta:
                            live_text += delta
                            self._ws_push("live_text", {"text": live_text})
                            # 流式文本即时口令触发: 提示词完整出现即发射,
                            # 不等句尾; KWS/句尾常规路径由防抖去重
                            if not live_fired:
                                hit = self._match_live_prompt(live_text)
                                if hit:
                                    live_fired = True
                                    snap = np.concatenate(speech_chunks) if speaking and speech_chunks else None
                                    self._enqueue_work('kws', (hit, '流式', snap))
                            # 演示模式锚点先行跳页: 锚点完整出现在字幕中即跳,
                            # 不等断句确认; pass-2 的重复匹配由 forward_only 去重
                            if not live_anchored and self._presentation_manager is not None:
                                try:
                                    seg = self._presentation_manager.handle_live_text(
                                        live_text, username=None, commit=False)
                                    if seg:
                                        live_anchored = True  # 先置位防同句重复入队
                                        from uuid import uuid4
                                        from app.control import ControlTarget
                                        meta = {'utterance_id': uuid4().hex}
                                        router = getattr(self, '_presentation_router', None)
                                        authority = getattr(router, 'authority', None)
                                        if authority is not None:
                                            epoch, generation, issued = authority.capture_auto_fence(ControlTarget.PRESENTATION)
                                            meta.update(boot_epoch=epoch, expected_generation=generation,
                                                        issued_monotonic=issued)
                                        self._enqueue_work('anchor', (seg, meta))
                                except Exception as e:
                                    logger.warning(f"live anchor error: {e}")
                    except Exception as e:
                        logger.warning(f"ParaformerStream feed failed: {e}")
                        self.log("[流式] 实时字幕旁路异常, 本次监听停用")
                        asr_stream = None

                for kind, offset in events:
                    if kind == 'start' and not speaking:
                        speaking = True
                        speech_chunks = list(pre_speech_chunks)
                        pre_speech_chunks.clear()
                    elif kind == 'end' and speaking:
                        total = np.concatenate(speech_chunks)
                        speech_chunks = []
                        speaking = False
                        end_idx = min(len(total), offset + SPEECH_TAIL_SAMPLES)
                        live_text = ''
                        live_fired = False
                        live_anchored = False
                        self._ws_push("live_text", {"text": ""})
                        self._enqueue_work('segment', total[:end_idx])

                if speaking:
                    total_samples = sum(len(c) for c in speech_chunks)
                    if total_samples >= MAX_DURATION_S * TARGET_SAMPLE_RATE:
                        total = np.concatenate(speech_chunks)
                        speech_chunks = []
                        speaking = False
                        live_text = ''
                        live_fired = False
                        live_anchored = False
                        self._ws_push("live_text", {"text": ""})
                        self._enqueue_work('segment', total)

        # 收尾: 停止监听时冲掉残余音频, 最后一句话不丢 (入队, dispatcher 排空)
        try:
            if len(pending) > 0:
                events = vad.feed(pending, is_final=True)
                for kind, offset in events:
                    if kind == 'start' and not speaking:
                        speaking = True
                        speech_chunks = list(pre_speech_chunks)
                    elif kind == 'end' and speaking:
                        total = np.concatenate(speech_chunks)
                        self._enqueue_work('segment', total)
                        speech_chunks = []
                        speaking = False
        except Exception as e:
            logger.warning(f"FSMN-VAD final flush failed: {e}")
        if speaking and speech_chunks:
            self._enqueue_work('segment', np.concatenate(speech_chunks))
        self._ws_push("live_text", {"text": ""})  # 停止监听: 清掉页面上的实时字幕行

    def _server_listen_loop_silero(self):
        """Two-stage VAD: energy for fast detection, Silero for confirmation."""

        speech_chunks = []
        silence_chunks = 0
        speaking = False
        pre_speech_chunks = []  # Buffer chunks before speech confirmed
        PRE_SPEECH_MAX = 10     # Keep ~300ms before speech starts
        ENERGY_SILENCE_LIMIT = 10  # ~300ms energy drop -> check Silero
        MAX_DURATION_S = VAD_MAX_SPEECH_MS / 1000.0  # 与浏览器通道一致(8s)

        while self._server_listening:
            self._audio_event.wait(timeout=0.03)
            self._audio_event.clear()
            energy_threshold = 0.005 + (self.vad_threshold / 100) * 0.045
            with self._buffer_lock:
                if not self._audio_buffer:
                    continue
                chunks = list(self._audio_buffer)
                self._audio_buffer.clear()

            audio = np.concatenate(chunks).flatten()
            energy = np.sqrt(np.mean(audio ** 2))

            if not speaking:
                if energy > energy_threshold:
                    # Speech detected - prepend buffered pre-speech chunks
                    speech_chunks.extend(pre_speech_chunks)
                    pre_speech_chunks.clear()
                    speech_chunks.append(audio)
                    speaking = True
                    silence_chunks = 0
                else:
                    # Buffer recent chunks in case speech starts soon
                    pre_speech_chunks.append(audio)
                    if len(pre_speech_chunks) > PRE_SPEECH_MAX:
                        pre_speech_chunks.pop(0)
            else:
                # Always append audio while speaking (including low-energy parts)
                speech_chunks.append(audio)
                if energy > energy_threshold:
                    silence_chunks = 0
                else:
                    silence_chunks += 1

            should_send = False

            # Stage 1: energy dropped, confirm with Silero VAD
            if speaking and silence_chunks >= ENERGY_SILENCE_LIMIT:
                total_audio = np.concatenate(speech_chunks)
                if len(total_audio) >= 8000:  # need at least 500ms for Silero
                    # Check last ~500ms with Silero VAD
                    tail = total_audio[-8000:]
                    try:
                        from app.vad import is_speech
                        has_speech, ratio = is_speech(tail, sample_rate=TARGET_SAMPLE_RATE, threshold=0.3)
                        if not has_speech:
                            should_send = True
                            self.log(f"Silero confirmed speech end (ratio={ratio:.2f})")
                        else:
                            # Silero says speech continues. Halve the counter
                            # (not reset) so the next Silero check happens sooner —
                            # this avoids cutting long utterances that have brief
                            # energy dips. Original comment was misleading.
                            silence_chunks = ENERGY_SILENCE_LIMIT // 2
                    except Exception:
                        # Silero failed, fall back to energy-only with longer wait
                        if silence_chunks >= ENERGY_SILENCE_LIMIT + 10:
                            should_send = True

            # Max duration forced send
            if len(speech_chunks) > 0:
                total_samples = sum(len(c) for c in speech_chunks)
                if total_samples >= MAX_DURATION_S * TARGET_SAMPLE_RATE:
                    should_send = True

            if should_send:
                total = np.concatenate(speech_chunks)
                speech_chunks.clear()
                speaking = False
                silence_chunks = 0
                self._enqueue_work('segment', total)

    def _dispatch_server_segment(self, total):
        """段级守门 + 分发, 两种断句后端 (FSMN/Silero) 共用:
        过短段、纯噪音段丢弃, 其余交给识别管线 (含内部分句)。"""
        capture_meta = None
        if isinstance(total, tuple):
            total, capture_meta = total
        if capture_meta is None:
            capture_meta = self._capture_metadata(total)
        duration = len(total) / TARGET_SAMPLE_RATE
        if len(total) < 3200:  # 200ms minimum speech
            return
        # L1: 极低能量段(纯风扇底噪)直接丢弃, 不做 Silero 分窗推理
        seg_peak = float(np.max(np.abs(total))) if total.size else 0.0
        if seg_peak < 0.01:
            return
        # 整段 Silero 一次扫描: 同时产出降噪过滤(语音占比)与分句段边界,
        # 取代原先 is_speech + get_speech_segments 的两遍全段窗口推理。
        # 环境噪音(风扇等)会成段送 ASR, SenseVoice 对噪音会产生流畅的
        # 乱码幻觉转录刷屏, 占比过低的段在这里丢弃。
        try:
            from app.vad import get_speech_segments
            segs = get_speech_segments(total, sample_rate=TARGET_SAMPLE_RATE, threshold=0.4)
        except Exception:
            segs = None  # Silero 不可用时退回原行为（不过滤, 分句内部再试）
        if segs is not None:
            speech_samples = sum(s['end'] - s['start'] for s in segs)
            ratio = speech_samples / len(total) if len(total) else 0.0
            if not segs or ratio <= 0.05:
                self.log(f"VAD filtered noise segment ({duration:.1f}s, ratio={ratio:.2f})")
                return

        self.log(f"Server audio: {duration:.1f}s")
        self.process_audio_array(total, speech_segments=segs, capture_meta=capture_meta)

    def _enqueue_work(self, kind, payload):
        """识别/执行任务入队 (采集线程调用, 永不阻塞采集)。
        队满丢最旧 —— 与音频缓冲溢出同策略, 过载时保实时性。"""
        if kind == 'segment':
            audio, meta = payload if isinstance(payload, tuple) else (payload, self._capture_metadata(payload))
            payload = (audio, self._freeze_capture(meta))
        elif kind == 'kws':
            meta = self._capture_metadata(payload[2]) if payload[2] is not None else self._capture_metadata([])
            meta.update(payload[3] if len(payload) > 3 and payload[3] else {})
            payload = (*payload[:3], self._freeze_capture(meta))
        elif kind == 'anchor':
            payload = (payload[0], self._freeze_capture(payload[1]))
        try:
            self._segment_queue.put_nowait((kind, payload))
        except queue.Full:
            try:
                self._segment_queue.get_nowait()
            except Exception:
                pass
            try:
                self._segment_queue.put_nowait((kind, payload))
            except Exception:
                pass
            self.log("识别队列积压, 丢弃最旧任务 (系统过载)")

    def _segment_dispatcher_loop(self, seg_queue, gen):
        """识别/执行专用线程: ASR 等待、PPT COM/桥跳转、就地声纹都在这里跑,
        采集循环不被阻塞, 识别期间 VAD/KWS/字幕继续喂入。
        退出条件: 监听已停止且队列排空 (保证收尾段不丢); 或代际更替——
        stop join 超时残留的旧线程必须退出, 严禁与新一代线程并发消费。"""
        while True:
            try:
                kind, payload = seg_queue.get(timeout=0.2)
            except queue.Empty:
                if not self._server_listening or self._dispatch_gen != gen:
                    break
                continue
            if self._dispatch_gen != gen:
                break
            try:
                if kind == 'segment':
                    self._dispatch_server_segment(payload)
                elif kind == 'kws':
                    prompt_text, source, audio, meta = payload
                    self._execute_kws_hit(prompt_text, source=source, audio=audio, capture_meta=meta)
                elif kind == 'anchor':
                    self._handle_live_anchor(payload)
                else:
                    logger.warning(f"unknown dispatcher task kind: {kind}")
            except Exception as e:
                logger.error(f"dispatcher task {kind} failed: {e}")

    def _relative_ppt_enabled_during_timeline(self) -> bool:
        """读取跟页期间是否接受已识别讲者的相对翻页口令。"""
        try:
            from app import storage as _storage
            return bool(_storage.get_tv3_speaker_gate())
        except Exception as e:
            logger.warning(f"读取跟页期间的声纹翻页口令设置失败: {e}")
            return False

    def _handle_live_anchor(self, payload):
        """流式锚点先行跳页 (dispatcher 线程执行, COM/桥调用不阻塞采集)。"""
        seg, meta = payload
        if isinstance(meta, dict) and meta.get("track_persisted") is not None:
            active, _, _ = self._live_track_policy(
                meta["track_id"], meta.get("candidate_users") or (), meta.get("verify_voiceprint", False),
                persisted=meta["track_persisted"], adapter=meta.get("adapter"),
            )
            if not active:
                self.log(f"[多轨] 轨 {meta['track_id']} 已停用或删除，拦截流式翻页")
                return
        if not self._presentation_manager.can_commit_hit(seg["position"], seg):
            return
        try:
            fields = ('boot_epoch', 'expected_generation', 'issued_monotonic',
                      'utterance_id', 'evidence_id', 'recognition_session_id', 'fence_id',
                      'capture_age_ms', 'ttl_ms')
            kwargs = {key: meta[key] for key in fields if key in meta} if isinstance(meta, dict) else {}
            ok, msg = self._ppt_goto(seg["page"], seg.get("click", 0), source="auto", capture_meta=meta if isinstance(meta, dict) and ("fence" in meta or "capture_ended_at" in meta) else None, **kwargs)
            self._update_timeline_from_receipt(seg, ok)
            self.log(f"[演示] 流式先行跳转: 第{seg['page']}页"
                     f"第{seg.get('click', 0)}步 ({'OK' if ok else msg})")
            self.add_emit_log(seg.get('username', ''),
                              f"[PPT] 演示·流式·{seg['anchor'][:12]}…",
                              ok, ir_bytes=seg["page"], error=None if ok else msg)
        except Exception as e:
            logger.warning(f"live anchor error: {e}")
