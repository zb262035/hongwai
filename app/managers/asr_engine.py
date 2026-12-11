# -*- coding: utf-8 -*-
"""ASR 引擎：模型装载/切换/转写的唯一实现 (从 listen_manager 提取)。

ListenManager 通过 facade 属性与方法委托使用本引擎, 对外契约不变。
SenseVoice 默认尝试 CUDA FP32，连续慢推理时可切到本地 INT8 CPU。
"""
import logging
import os
import re
import threading
import time

from app.config import (
    ASR_LATENCY_TARGET_MS,
    SENSEVOICE_MODEL_DIR, SENSEVOICE_FILES, SENSEVOICE_INT8_ENCODER,
    VOSK_MODEL_DIR, VOSK_FULL_MODEL_DIR, TARGET_SAMPLE_RATE,
)

logger = logging.getLogger(__name__)

_SLOW_ENCODER_MS = 250
_SLOW_ENCODER_STREAK = 4
_MAX_TIMED_UTTERANCE_S = 8

# Lazy imports (重库延后到首次实例化)
torch = None
np = None
SenseVoiceSmall = None
VoskModel = None
VoskRecognizer = None


def _init_imports():
    global torch, np, SenseVoiceSmall, VoskModel, VoskRecognizer
    if torch is not None:
        return
    import torch as _torch
    import numpy as _np
    torch = _torch
    np = _np
    try:
        from sensevoice.onnx.sense_voice_ort_session import SenseVoiceInferenceSession
        SenseVoiceSmall = SenseVoiceInferenceSession
        logger.info("SenseVoice ONNX import OK")
    except Exception as e:
        logger.warning(f"sensevoice-onnx not available: {e}")
    try:
        from vosk import Model as VM, KaldiRecognizer as KR
        VoskModel = VM
        VoskRecognizer = KR
        logger.info("Vosk import OK")
    except Exception as e:
        logger.warning(f"Vosk not available: {e}")


def _register_nvidia_pip_dll_dirs():
    """pip 安装的 nvidia-*-cu12 包把 CUDA/cuDNN DLL 放在
    site-packages/nvidia/*/bin，不在默认搜索路径——不注册的话
    onnxruntime CUDA EP 会静默回退 CPU (缺 cudnn64_9.dll 等)。"""
    if not hasattr(os, 'add_dll_dir'):
        return
    try:
        import site
        for sp in site.getsitepackages():
            for sub in ('cudnn/bin', 'cublas/bin', 'cuda_runtime/bin',
                        'cufft/bin', 'cuda_nvrtc/bin'):
                d = os.path.join(sp, 'nvidia', *sub.split('/'))
                if os.path.isdir(d):
                    try:
                        os.add_dll_dir(d)
                    except OSError:
                        pass
    except Exception:
        pass

# Lazy imports
torch = None
np = None
SenseVoiceSmall = None
VoskModel = None
VoskRecognizer = None



class ASREngine:
    AVAILABLE_MODELS = {
        # speed 标注基于 2026-09 基准 (RTX 3060 Laptop): GPU 上 fp32 最快(~35ms),
        # int8 量化算子不走 CUDA EP 高效内核反而慢 4 倍; int8 价值在 CPU (快约 2 倍),
        # CUDA 加载失败时自动切换 int8 兜底
        "sensevoice": {"name": "SenseVoice (ONNX FP32)", "version": "FP32",
                       "speed": "Fastest (GPU)", "accuracy": "High"},
        "sensevoice-int8": {"name": "SenseVoice (int8 量化)", "version": "INT8",
                            "speed": "Fast (CPU)", "accuracy": "High"},
        "vosk": {"name": "Vosk", "version": "0.22",
                 "speed": "Fast", "accuracy": "Medium"},
    }

    def __init__(self, *, model_id=None):
        if model_id is not None and model_id not in self.AVAILABLE_MODELS:
            raise ValueError(f"Unknown ASR model: {model_id}")
        _init_imports()
        if model_id is None:
            # 应用启动时恢复上次模型。离线回放传入明确模型，不连接运行数据库。
            try:
                from app import storage as _storage
                persisted = _storage.get_setting('asr_model')
            except Exception:
                persisted = None
            model_id = persisted if persisted in self.AVAILABLE_MODELS else "sensevoice"
        # 缺省 fp32: CUDA EP 可用时最快 (实测 GPU fp32≈35ms < int8-CPU≈78ms)。
        # CUDA 加载失败时 _load_sensevoice_model 会自动切换 int8 (CPU 上快约 2 倍)
        self.current_model = model_id
        self.asr_model = None
        self.asr_frontend = None
        self._sensevoice_loaded_at = None
        self._sensevoice_last_completed_at = None
        self.vosk_model = None
        self.vosk_recognizer = None

        self._model_loaded = {}
        self._slow_cuda_runs = 0
        self._int8_fallback_unavailable = False
        # 手动卸载状态：卸载后切换模型/识别都不自动加载，
        # 只有显式 load（装载按钮/注册动作）才恢复
        self._manual_unloaded = False
        self._gpu_available = self._check_gpu_support()
        self._model_lock = threading.Lock()

    def gpu_status(self):
        return self._gpu_available


    def _check_gpu_support(self):
        info = {"cuda": False, "directml": False, "onnx_gpu": False, "onnx_providers": []}
        if torch is not None:
            try:
                info["cuda"] = torch.cuda.is_available()
                if info["cuda"]:
                    info["cuda_device"] = torch.cuda.get_device_name(0)
            except Exception:
                pass
        try:
            import onnxruntime as ort
            providers = ort.get_available_providers()
            info["onnx_providers"] = providers
            if 'CUDAExecutionProvider' in providers:
                info["onnx_gpu"] = True
                info["onnx_provider"] = "CUDAExecutionProvider"
                info["onnx_provider_name"] = "CUDA"
            elif 'DmlExecutionProvider' in providers:
                info["onnx_gpu"] = True
                info["onnx_provider"] = "DmlExecutionProvider"
                info["onnx_provider_name"] = "DirectML"
            else:
                info["onnx_provider"] = "CPUExecutionProvider"
                info["onnx_provider_name"] = "CPU"
        except Exception:
            pass
        return info

    def _detect_onnx_gpu(self):
        return 0 if "CUDAExecutionProvider" in self._gpu_available.get("onnx_providers", ()) else -1


    def _resolve_vosk_dir(self):
        """Prefer the full Vosk model when downloaded; fall back to small."""
        for d in (VOSK_FULL_MODEL_DIR, VOSK_MODEL_DIR):
            if os.path.exists(d):
                return d
        return None

    def get_available_models(self):
        available = {}
        if SenseVoiceSmall is not None:
            base = [f for f in SENSEVOICE_FILES if f != "sense-voice-encoder.onnx"]
            if all(os.path.exists(os.path.join(SENSEVOICE_MODEL_DIR, f)) for f in base):
                available["sensevoice"] = self.AVAILABLE_MODELS["sensevoice"]
                if os.path.exists(os.path.join(SENSEVOICE_MODEL_DIR, SENSEVOICE_INT8_ENCODER)):
                    available["sensevoice-int8"] = self.AVAILABLE_MODELS["sensevoice-int8"]
        if VoskModel is not None:
            if self._resolve_vosk_dir():
                available["vosk"] = self.AVAILABLE_MODELS["vosk"]
        return available

    def get_current_model(self):
        return self.current_model

    def set_model(self, model_id):
        if model_id in self.AVAILABLE_MODELS:
            with self._model_lock:
                old = self.current_model
                if old != model_id:
                    # 切换时卸载旧模型：Vosk 全量 ~1.5GB 内存 / ONNX 会话占显存
                    self._unload_asr_family(old)
                self._slow_cuda_runs = 0
                self._int8_fallback_unavailable = False
                self.current_model = model_id
            try:
                from app import storage as _storage
                _storage.set_setting('asr_model', model_id)  # 重启后保持选择
            except Exception:
                pass
            if self._manual_unloaded:
                # 手动卸载状态下只切换选择，不自动装载
                logger.info(f"ASR model switched to {model_id} (stays unloaded, manual mode)")
                return True, f"Model set to {model_id}（当前处于卸载状态，需手动装载）"
            self.load_asr_model()
            return True, f"Model set to {model_id}"
        return False, f"Unknown model: {model_id}"

    def unload_asr_model(self):
        """Unload all ASR models to free memory. Enters manual mode: nothing
        auto-loads afterwards — only explicit load (button / registration)."""
        with self._model_lock:
            self._unload_asr_family(None)
            self._manual_unloaded = True  # M6: 锁内置位, 消除卸载后自动复活的竞态窗口
        # 主动归还显存（torch 缓存池 + ONNX Runtime arena 依赖对象销毁）
        try:
            import gc
            gc.collect()
            if torch is not None and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        logger.info("ASR models unloaded (manual mode: no auto reload)")
        return True, "ASR model unloaded"

    def _unload_asr_family(self, model_id):
        """Free memory of one ASR model family (None = all)."""
        if model_id in (None, "sensevoice", "sensevoice-int8"):
            self._slow_cuda_runs = 0
            self._int8_fallback_unavailable = False
            self.asr_model = None
            self.asr_frontend = None
            self._sensevoice_loaded_at = None
            self._sensevoice_last_completed_at = None
            self._model_loaded.pop("sensevoice", None)
            self._model_loaded.pop("sensevoice-int8", None)
        if model_id in (None, "vosk"):
            self.vosk_model = None
            self._model_loaded.pop("vosk", None)

    def load_asr_model(self):
        self._manual_unloaded = False  # 显式装载退出手动模式
        if self._model_loaded.get(self.current_model):
            return
        with self._model_lock:
            if self.current_model in ("sensevoice", "sensevoice-int8"):
                self._load_sensevoice_model()
            elif self.current_model == "vosk":
                self._load_vosk_model()

    def _load_sensevoice_model(self):
        model_id = self.current_model  # "sensevoice" (FP32) or "sensevoice-int8" (量化)
        if self._model_loaded.get(model_id):
            logger.debug(f"{model_id} already loaded, skipping")
            return
        if SenseVoiceSmall is None:
            logger.warning("SenseVoice not available")
            return
        try:
            local_path = SENSEVOICE_MODEL_DIR
            encoder = (SENSEVOICE_INT8_ENCODER if model_id == "sensevoice-int8"
                       else "sense-voice-encoder.onnx")
            required = [f for f in SENSEVOICE_FILES if f != "sense-voice-encoder.onnx"] + [encoder]
            if not all(os.path.exists(os.path.join(local_path, f)) for f in required):
                logger.error(f"SenseVoice model files missing (encoder={encoder})")
                return

            from sensevoice.utils.frontend import WavFrontend
            frontend = WavFrontend(os.path.join(local_path, 'am.mvn'))

            gpu_id = -1 if model_id == "sensevoice-int8" else self._detect_onnx_gpu()
            # CUDA EP 依赖的 cuDNN/cuBLAS DLL 需先注册才能加载 (否则静默回退 CPU)
            if gpu_id == 0:
                _register_nvidia_pip_dll_dirs()
            import multiprocessing
            optimal_threads = max(1, min(multiprocessing.cpu_count(), 4))

            model = SenseVoiceSmall(
                os.path.join(local_path, "embedding.npy"),
                os.path.join(local_path, encoder),
                os.path.join(local_path, "chn_jpn_yue_eng_ko_spectok.bpe.model"),
                gpu_id,
                optimal_threads
            )
            self.asr_frontend = frontend
            self.asr_model = model
            self._sensevoice_loaded_at = time.perf_counter()
            self._sensevoice_last_completed_at = None
            self._model_loaded[model_id] = True
            # 诚实监控: 读实际会话的 provider (编译期列表含 CUDA 不代表加载成功,
            # cuDNN 缺失时会静默回退 CPU, 之前的 gpu_debug 一直在误导)
            try:
                actual = list(self.asr_model.encoder.session.get_providers())
            except Exception:
                actual = []
            if actual:
                self._gpu_available['onnx_actual_providers'] = actual
                if any('CUDA' in p for p in actual):
                    self._gpu_available['onnx_gpu'] = True
                    self._gpu_available['onnx_provider'] = actual[0]
                    self._gpu_available['onnx_provider_name'] = 'CUDA'
                elif any('Dml' in p for p in actual):
                    self._gpu_available['onnx_gpu'] = True
                    self._gpu_available['onnx_provider'] = 'DmlExecutionProvider'
                    self._gpu_available['onnx_provider_name'] = 'DirectML'
                else:
                    self._gpu_available['onnx_gpu'] = False
                    self._gpu_available['onnx_provider'] = 'CPUExecutionProvider'
                    self._gpu_available['onnx_provider_name'] = 'CPU'
            backend = self._gpu_available.get('onnx_provider_name', '未知')
            logger.info(f"SenseVoice model loaded (encoder={encoder}, 实际后端={backend}, "
                        f"providers={actual or '?'})")
            if backend == 'CPU' and gpu_id == 0:
                # CPU 兜底自适应: fp32 在 CPU 上比 int8 慢约 2 倍, 自动切换
                # (仅本次运行时切换, 不覆盖用户的持久化模型选择)
                if (model_id == "sensevoice"
                        and os.path.exists(os.path.join(
                            local_path, SENSEVOICE_INT8_ENCODER))):
                    logger.warning("CUDA EP 加载失败, ASR 运行在 CPU 上 —— "
                                   "已自动切换到 int8 编码器 (CPU 上快约 2 倍)")
                    self._unload_asr_family('sensevoice')
                    self.current_model = 'sensevoice-int8'
                    self._load_sensevoice_model()
                    return
                logger.warning("ASR 运行在 CPU 上：CUDA EP 加载失败 (通常是 cuDNN 9 / "
                               "CUDA 12 DLL 缺失, pip 安装 nvidia-cudnn-cu12 等可修复)")
        except Exception as e:
            logger.error(f"SenseVoice load error: {e}")
            import traceback; traceback.print_exc()

    def _load_vosk_model(self):
        if self._model_loaded.get("vosk"):
            return
        if VoskModel is None:
            return
        try:
            model_dir = self._resolve_vosk_dir()
            if model_dir:
                # 抑制 Kaldi 内部 LOG 刷屏（模型加载时会打几十行技术细节）
                try:
                    import vosk as _vosk
                    if hasattr(_vosk, 'SetLogLevel'):
                        _vosk.SetLogLevel(-1)
                except Exception:
                    pass
                self.vosk_model = VoskModel(model_dir)
                self._model_loaded["vosk"] = True
                logger.info(f"Vosk model loaded from {model_dir}")
        except Exception as e:
            logger.error(f"Vosk load error: {e}")


    def transcribe(self, audio_bytes, waveform=None):
        # SenseVoice 的 fbank 有可变状态。锁同时保护推理、装载和切换。
        started = time.perf_counter()
        with self._model_lock:
            acquired = time.perf_counter()
            if self.current_model == "sensevoice" and self._slow_cuda_runs >= _SLOW_ENCODER_STREAK:
                self._fallback_slow_cuda()
            if self.current_model in ("sensevoice", "sensevoice-int8"):
                return self._transcribe_sensevoice(audio_bytes, waveform, started=started, acquired=acquired)
            if self.current_model == "vosk":
                return self._transcribe_vosk(audio_bytes, waveform)
        return ""

    def _fallback_slow_cuda(self):
        self._slow_cuda_runs = 0
        if not os.path.isfile(os.path.join(SENSEVOICE_MODEL_DIR, SENSEVOICE_INT8_ENCODER)):
            self._int8_fallback_unavailable = True
            logger.warning("SenseVoice CUDA 持续耗时较高，本地缺少 INT8 CPU 编码器")
            return
        self.current_model = "sensevoice-int8"
        self._load_sensevoice_model()
        if self._model_loaded.get("sensevoice-int8"):
            self._model_loaded.pop("sensevoice", None)
            logger.warning("SenseVoice CUDA 连续 %d 句编码解码超过 %dms，本次运行改用 INT8 CPU",
                           _SLOW_ENCODER_STREAK, _SLOW_ENCODER_MS)
        else:
            # 加载失败时旧前端和会话仍有效，当前运行只尝试一次。
            self.current_model = "sensevoice"
            self._int8_fallback_unavailable = True
            logger.warning("SenseVoice INT8 CPU 加载失败，继续使用已加载的 CUDA 会话")

    def _transcribe_sensevoice(self, audio_bytes, waveform, *, started, acquired):
        if not (self.asr_model and self.asr_frontend):
            return ""
        try:
            if waveform is None:
                waveform = self._preprocess_audio(audio_bytes)
                if waveform is None:
                    return ""
            begin = time.perf_counter()
            feats = self.asr_frontend.get_features(waveform)
            encoder_start = time.perf_counter()
            result = self.asr_model(feats[None, ...], language=3, use_itn=False)
            completed = time.perf_counter()
            encoder_ms = (completed - encoder_start) * 1000
            utterance_s = len(waveform) / TARGET_SAMPLE_RATE
            provider = self._gpu_available.get("onnx_provider")
            previous = self._sensevoice_last_completed_at
            self._sensevoice_last_completed_at = completed
            total_ms = (completed - started) * 1000
            if total_ms >= ASR_LATENCY_TARGET_MS:
                age_s = completed - self._sensevoice_loaded_at if self._sensevoice_loaded_at is not None else None
                idle_s = max(0.0, acquired - previous) if previous is not None else None
                logger.info(
                    "SenseVoice latency model=%s provider=%s completed_unix_ms=%d worker=%d "
                    "session_age_s=%s idle_s=%s audio_s=%.3f frames=%d "
                    "lock_ms=%.1f prepare_ms=%.1f frontend_ms=%.1f encoder_decode_ms=%.1f total_ms=%.1f",
                    self.current_model, provider, int(time.time() * 1000), threading.get_ident(),
                    round(age_s, 3) if age_s is not None else "-", round(idle_s, 3) if idle_s is not None else "-",
                    utterance_s, len(feats), (acquired - started) * 1000, (begin - acquired) * 1000,
                    (encoder_start - begin) * 1000, encoder_ms, total_ms,
                )
            if (self.current_model == "sensevoice" and not self._int8_fallback_unavailable
                    and provider == "CUDAExecutionProvider"
                    and 0 < utterance_s <= _MAX_TIMED_UTTERANCE_S):
                if encoder_ms >= _SLOW_ENCODER_MS:
                    self._slow_cuda_runs += 1
                    logger.info("SenseVoice CUDA 慢推理: %.2fs/%d帧，前端 %.0fms，编码解码 %.0fms，连续 %d/%d",
                                utterance_s, len(feats), (encoder_start - begin) * 1000, encoder_ms,
                                self._slow_cuda_runs, _SLOW_ENCODER_STREAK)
                else:
                    self._slow_cuda_runs = 0
            if isinstance(result, str):
                text = result
            elif isinstance(result, (list, tuple)) and len(result) > 0:
                text = str(result[0]) if result[0] else ""
            else:
                text = str(result) if result else ""
            return self._clean_asr_text(text)
        except Exception as e:
            logger.error(f"SenseVoice error: {e}")
            return ""

    def _transcribe_vosk(self, audio_bytes, waveform=None):
        if not self._model_loaded.get("vosk") or not self.vosk_model:
            return ""
        try:
            if waveform is None:
                waveform = self._preprocess_audio(audio_bytes)
                if waveform is None:
                    return ""
            audio_int16 = (waveform * 32767).astype(np.int16)
            rec = VoskRecognizer(self.vosk_model, TARGET_SAMPLE_RATE)
            rec.SetWords(False)
            rec.AcceptWaveform(audio_int16.tobytes())
            return json.loads(rec.FinalResult()).get("text", "").strip()
        except Exception as e:
            logger.error(f"Vosk error: {e}")
            return ""

    def _clean_asr_text(self, text):
        text = re.sub(r'<\|[^|]+\|>', '', text)
        return text.replace(' ', '').strip()

