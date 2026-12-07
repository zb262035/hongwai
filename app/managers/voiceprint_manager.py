"""Voiceprint management: registration, verification, identification.

Optimizations over original:
- Silero VAD for silence removal (with energy-based fallback)
- Global singleton model sessions (loaded once, reused)
- Thread-safe model access with locks
"""
import base64
import glob
import io
import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timezone

import numpy as np

from app.config import (
    CAMPPLUS_MODEL_DIR, ERES2NETV2_MODEL_DIR, ERES2NETV2_MODEL_FILE,
    WESPEAKER_MODEL_DIR, DEFAULT_SIMILARITY_THRESHOLD,
    AUDIO_NORMALIZE_PEAK, TARGET_SAMPLE_RATE,
    ASNORM_Z_THRESHOLD, ASNORM_MIN_USERS, ASNORM_PRIOR_STRENGTH, AS_NORM_HARD_GATE,
    VP_STORED_SAMPLES_MAX, ENHANCE_NEW_SHARE, ENHANCE_MIN_CENTROID_SIM,
    CONFUSION_WARN_SIM, CONFUSION_MIN_MARGIN,
    AMBIENT_NOISE_PATH, VP_ROW_DOMAIN_SHORT_S,
)
from app.managers.user_manager import is_safe_username

logger = logging.getLogger(__name__)

# Lazy imports for heavy libraries
torch = None
torchaudio = None
WeSpeakerModel = None
CAMPlusModel = None
CAMPlusFBank = None
ERes2NetV2Model = None

def _init_imports():
    global torch, torchaudio, WeSpeakerModel
    global CAMPlusModel, CAMPlusFBank, ERes2NetV2Model
    if torch is not None:
        return
    import torch as _torch
    import torchaudio as _torchaudio
    torch = _torch
    torchaudio = _torchaudio
    try:
        import wespeakerruntime as ws
        WeSpeakerModel = ws
    except ImportError:
        logger.warning("WeSpeaker not available")
    try:
        from speakerlab.models.campplus.DTDNN import CAMPPlus as _CP
        from speakerlab.process.processor import FBank as _FB
        from speakerlab.models.eres2net.ERes2NetV2 import ERes2NetV2 as _E2V2
        CAMPlusModel = _CP
        CAMPlusFBank = _FB
        ERes2NetV2Model = _E2V2
    except ImportError:
        logger.warning("speakerlab not available (CAM++/ERes2NetV2 models)")


class VoiceprintManager:
    AVAILABLE_MODELS = {
        "campplus": {
            "name": "CAM++ (3D-Speaker)",
            "version": "ModelScope CAM++",
            "description": "Best Chinese speaker verification, 7.2M params",
            "speed": "Fast",
            "accuracy": "High"
        },
        "eres2netv2": {
            "name": "ERes2NetV2 (3D-Speaker)",
            "version": "zh-cn 16k-common (200k spkrs)",
            "description": "Best short-utterance Chinese speaker verification, 17.9M params",
            "speed": "Fast",
            "accuracy": "Best"
        },
        "wespeaker": {
            "name": "WeSpeaker",
            "version": "ResNet34 (Chinese)",
            "description": "High accuracy, optimized for Chinese",
            "speed": "Fast",
            "accuracy": "High"
        }
    }

    def __init__(self, user_manager=None):
        _init_imports()
        self._user_manager = user_manager
        self.wespeaker_model = None
        self.campplus_model = None
        self.campplus_fbank = None
        self.eres2netv2_model = None
        self.eres2netv2_fbank = None
        # 恢复上次的模型选择（持久化于 settings 表，缺省 ERes2NetV2）。
        # 管理器在 lifespan 的 init_db 之前实例化，首次运行时表尚不存在。
        try:
            from app import storage as _storage
            persisted = _storage.get_setting('voiceprint_model')
        except Exception:
            persisted = None
        self.current_model = persisted if persisted in self.AVAILABLE_MODELS else "eres2netv2"
        # 实际加载成功的模型族（加载失败回退时与 current_model 不同，
        # 声纹读写必须按"实际加载的族"来命名文件）
        self._active_family = None
        self._legacy_migrated = False
        # 手动卸载状态：卸载后切换模型/识别都不自动加载，
        # 只有显式 load_model（装载按钮/注册动作）才恢复
        self._manual_unloaded = False
        self._test_threshold = DEFAULT_SIMILARITY_THRESHOLD
        self.device = self._detect_device()
        self._model_lock = threading.RLock()
        self._embedding_cache = {}  # username -> tensor (in-memory cache)
        self._embedding_cache_ts = {}  # username -> file mtime
        self._cache_lock = threading.Lock()  # Protect cache operations
        self._register_lock = threading.Lock()  # M12: 同用户并发 register/enhance 互斥
        self._ambient_noise = None       # 真实环境噪声缓存 (16k 1-D tensor)
        self._ambient_noise_ts = 0.0
        logger.info(f"VoiceprintManager initialized: device={self.device}, models_loaded=False")

    @property
    def loaded(self):
        """Whether any speaker-verification model family is loaded."""
        return (self.eres2netv2_model is not None
                or self.campplus_model is not None
                or self.wespeaker_model is not None)

    def _detect_device(self):
        if torch is None:
            return "cpu"
        try:
            if torch.cuda.is_available():
                logger.info(f"CUDA GPU: {torch.cuda.get_device_name(0)}")
                return "cuda"
        except Exception:
            pass
        return "cpu"

    def load_model(self):
        self._manual_unloaded = False  # 显式装载退出手动模式
        logger.info(f"load_model() called: current_model={self.current_model}, models_loaded={self.loaded}")
        with self._model_lock:
            if self.current_model == "eres2netv2":
                self._load_eres2netv2_model()
            elif self.current_model == "campplus":
                self._load_campplus_model()
            elif self.current_model == "wespeaker":
                self._load_wespeaker_model()
        self._migrate_legacy_voiceprints()
        logger.info(f"load_model() finished: active_family={self._active_family}, eres2netv2={self.eres2netv2_model is not None}, campplus={self.campplus_model is not None}, wespeaker={self.wespeaker_model is not None}")

    def set_model(self, model_id):
        if model_id in self.AVAILABLE_MODELS:
            was_manual = self._manual_unloaded
            with self._model_lock:
                self.current_model = model_id
                self._active_family = None
                self.wespeaker_model = None
                self.campplus_model = None
                self.campplus_fbank = None
                self.eres2netv2_model = None
                self.eres2netv2_fbank = None
                if not was_manual:
                    self.load_model()  # 锁内装载（load_model 会清除手动标志）
            from app import storage as _storage
            _storage.set_setting('voiceprint_model', model_id)  # 重启后保持选择
            # 每个模型的声纹独立存档(见 _vp_path)，切换后按新模型的文件加载；
            # 缓存清空只是防串用，不会丢失任何模型的注册数据。
            self.invalidate_embedding_cache()
            # L5: 切换后释放旧模型驻留的 CUDA 缓存
            try:
                import gc
                gc.collect()
                if torch is not None and torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            if was_manual:
                # 手动卸载状态下只切换选择，不自动装载
                logger.info(f"Voiceprint model switched to {model_id} (stays unloaded, manual mode)")
                return True, f"Model set to {model_id}（当前处于卸载状态，需手动装载）"
            return True, f"Model set to {model_id}"
        return False, f"Unknown model: {model_id}"

    def unload_model(self):
        """Unload all voiceprint models to free GPU/CPU memory. Enters manual
        mode: nothing auto-loads afterwards — only explicit load_model
        (button / registration) restores models."""
        with self._model_lock:
            self.eres2netv2_model = None
            self.eres2netv2_fbank = None
            self.campplus_model = None
            self.campplus_fbank = None
            self.wespeaker_model = None
            self._active_family = None
        self._manual_unloaded = True
        self.invalidate_embedding_cache()
        # 主动归还显存：torch CUDA 缓存分配器默认保留内存池不还给驱动，
        # 置 None 只释放引用，必须 empty_cache 才真正降显存占用
        try:
            import gc
            gc.collect()
            if torch is not None and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        logger.info("Voiceprint models unloaded (manual mode: no auto reload)")
        return True, "Voiceprint models unloaded"

    @staticmethod
    def _as_stacked(t):
        """声纹张量统一为 (K, 192): 第 0 行质心, 1..K-1 逐样本嵌入。
        旧格式为 1-D (192,) 单质心 → 视为仅质心 (K=1)。"""
        if t.dim() == 1:
            return t.view(1, -1)
        return t

    def _load_voiceprint(self, path):
        """加载声纹文件 → (stacked (K,192), row_durations)。
        新格式为 {"stacked":..., "row_durations":[...]} —— 行时长标签, 第0行
        质心为 None(域中性); 旧格式纯张量 → 时长全 None, 所有行与任何语句
        时长兼容 (平滑迁移, 行为与改造前一致)。"""
        t = torch.load(path, weights_only=True, map_location='cpu')
        if isinstance(t, dict):
            stacked = self._as_stacked(t.get("stacked"))
            durs = list(t.get("row_durations") or [])
        else:
            stacked = self._as_stacked(t)
            durs = []
        durs = (durs + [None] * stacked.shape[0])[:stacked.shape[0]]
        return stacked, durs

    def _load_stacked(self, path):
        return self._load_voiceprint(path)[0]

    def _save_voiceprint(self, stacked, row_durations, path):
        """原子保存: 堆叠矩阵 + 逐行时长标签 (第0行质心 = None 域中性)。"""
        self._atomic_save({"stacked": stacked, "row_durations": list(row_durations)}, path)

    @staticmethod
    def _merge_sample_rows(prev_rows, prev_durs, new_rows, new_durs):
        """逐样本池合并: 短/长域各自独立 FIFO, 每域上限 VP_STORED_SAMPLES_MAX//2
        —— 长段素材与短口令素材互不挤占, 新素材只淘汰本域最老的行。
        无时长标签(旧档)的行归入长域桶 (打分时它们与任何语句时长兼容)。"""
        def dom(d):
            return 'short' if (d is not None and d < VP_ROW_DOMAIN_SHORT_S) else 'long'
        cap_each = max(4, VP_STORED_SAMPLES_MAX // 2)
        buckets = {'long': ([], []), 'short': ([], [])}
        for r, d in zip(list(prev_rows) + list(new_rows),
                        list(prev_durs) + list(new_durs)):
            b_rows, b_durs = buckets[dom(d)]
            b_rows.append(r.squeeze() if r.dim() > 1 else r)
            b_durs.append(d)
            while len(b_rows) > cap_each:
                b_rows.pop(0)
                b_durs.pop(0)
        rows = buckets['long'][0] + buckets['short'][0]
        durs = buckets['long'][1] + buckets['short'][1]
        return rows, durs

    def _vp_path(self, username, family=None):
        """Per-model voiceprint file path: <username>__<family>.pt."""
        family = family or self._active_family or self.current_model
        return os.path.join('data/voiceprints', f'{username}__{family}.pt')

    def get_registered_models(self, username):
        """List model families for which this user has a voiceprint file."""
        if not is_safe_username(username):
            return []
        vp_dir = 'data/voiceprints'
        result = []
        if os.path.isdir(vp_dir):
            prefix = f'{username}__'
            for f in os.listdir(vp_dir):
                if f.startswith(prefix) and f.endswith('.pt'):
                    result.append(f[len(prefix):-3])
        return result

    def _migrate_legacy_voiceprints(self):
        """One-time: rename legacy <username>.pt to <username>__<family>.pt."""
        if self._legacy_migrated:
            return
        self._legacy_migrated = True
        vp_dir = 'data/voiceprints'
        if not os.path.isdir(vp_dir):
            return
        for path in glob.glob(os.path.join(vp_dir, '*.pt')):
            base = os.path.basename(path)[:-3]
            if '__' in base or not is_safe_username(base):
                continue
            username = base
            meta = self.get_status(username) or {}
            family = meta.get('voiceprint_model')
            if family not in self.AVAILABLE_MODELS:
                # ERes2NetV2 于 2026-08-22 接入：此前注册的旧声纹都是 CAM++ 的
                reg = str(meta.get('registered_at') or '')
                family = 'campplus' if reg < '2026-08-22' else 'eres2netv2'
            new_path = self._vp_path(username, family)
            if os.path.exists(new_path):
                continue
            try:
                os.rename(path, new_path)
                meta['voiceprint_model'] = family
                if self._user_manager:
                    self._user_manager.update_voiceprint_metadata(username, meta)
                logger.info(f"Migrated legacy voiceprint: {username}.pt -> {os.path.basename(new_path)}")
            except OSError as e:
                logger.warning(f"Voiceprint migration failed for {username}: {e}")

    def _load_campplus_model(self):
        logger.info(f"_load_campplus_model() called: campplus_model is {'None' if self.campplus_model is None else 'loaded'}")
        if self.campplus_model is not None:
            logger.debug("CAM++ already loaded, skipping")
            return
        if CAMPlusModel is None:
            logger.warning("speakerlab not available, falling back to WeSpeaker")
            self._load_wespeaker_model()
            return
        try:
            logger.info("Starting CAM++ model loading...")
            local_model_path = CAMPPLUS_MODEL_DIR
            pretrained_file = os.path.join(local_model_path, 'campplus_cn_common.bin')
            logger.info(f"Looking for model file: {pretrained_file}")
            if not os.path.exists(pretrained_file):
                logger.warning("CAM++ model not found locally, downloading from ModelScope")
                from modelscope.hub.snapshot_download import snapshot_download
                model_id = 'iic/speech_campplus_sv_zh-cn_16k-common'
                cache_dir = snapshot_download(model_id, revision='v1.0.0')
                pretrained_file = os.path.join(cache_dir, 'campplus_cn_common.bin')
            if not os.path.exists(pretrained_file):
                logger.error(f"CAM++ model file not found: {pretrained_file}")
                self._load_wespeaker_model()
                return
            logger.info(f"Loading weights from {pretrained_file}")
            pretrained_state = torch.load(pretrained_file, map_location=self.device, weights_only=True)
            logger.info("Creating CAMPPlus model instance...")
            self.campplus_model = CAMPlusModel(feat_dim=80, embedding_size=192)
            logger.info("Loading state dict...")
            self.campplus_model.load_state_dict(pretrained_state)
            self.campplus_model.eval()
            logger.info(f"Moving model to {self.device}...")
            self.campplus_model.to(self.device)
            self.campplus_fbank = CAMPlusFBank(80, sample_rate=TARGET_SAMPLE_RATE, mean_nor=True)
            self._active_family = "campplus"
            logger.info(f"CAM++ model loaded successfully on {self.device}")
        except Exception as e:
            logger.error(f"CAM++ load error: {e}")
            self._load_wespeaker_model()

    def _extract_campplus_embedding(self, waveform):
        try:
            if waveform.dim() == 1:
                waveform = waveform.unsqueeze(0)
            with self._model_lock:  # H6
                if self.campplus_model is None or self.campplus_fbank is None:
                    return None
                feat = self.campplus_fbank(waveform).unsqueeze(0).to(self.device)
                with torch.no_grad():
                    emb = self.campplus_model(feat).detach().squeeze(0).cpu()
            return emb
        except Exception as e:
            logger.error(f"CAM++ embedding error: {e}")
            return None

    def _load_eres2netv2_model(self):
        if self.eres2netv2_model is not None:
            logger.debug("ERes2NetV2 already loaded, skipping")
            return
        if ERes2NetV2Model is None:
            logger.warning("speakerlab not available, falling back to CAM++")
            self._load_campplus_model()
            return
        try:
            pretrained_file = os.path.join(ERES2NETV2_MODEL_DIR, ERES2NETV2_MODEL_FILE)
            if not os.path.exists(pretrained_file):
                logger.error(f"ERes2NetV2 model file not found: {pretrained_file}, falling back to CAM++")
                self._load_campplus_model()
                return
            state = torch.load(pretrained_file, map_location=self.device, weights_only=True)
            self.eres2netv2_model = ERes2NetV2Model(
                feat_dim=80, embedding_size=192, m_channels=64,
                baseWidth=26, scale=2, expansion=2)
            self.eres2netv2_model.load_state_dict(state)
            self.eres2netv2_model.eval()
            self.eres2netv2_model.to(self.device)
            # Same 80-dim FBank frontend as CAM++
            self.eres2netv2_fbank = CAMPlusFBank(80, sample_rate=TARGET_SAMPLE_RATE, mean_nor=True)
            self._active_family = "eres2netv2"
            logger.info(f"ERes2NetV2 model loaded successfully on {self.device}")
        except Exception as e:
            logger.error(f"ERes2NetV2 load error: {e}, falling back to CAM++")
            self._load_campplus_model()

    def _extract_eres2netv2_embedding(self, waveform):
        try:
            if waveform.dim() == 1:
                waveform = waveform.unsqueeze(0)
            with self._model_lock:  # H6: 与 set_model/unload 互斥
                if self.eres2netv2_model is None or self.eres2netv2_fbank is None:
                    return None
                feat = self.eres2netv2_fbank(waveform).unsqueeze(0).to(self.device)
                with torch.no_grad():
                    emb = self.eres2netv2_model(feat).detach().squeeze(0).cpu()
            return emb
        except Exception as e:
            logger.error(f"ERes2NetV2 embedding error: {e}")
            return None

    def _load_wespeaker_model(self):
        if self.wespeaker_model is not None:
            return
        if WeSpeakerModel is None:
            logger.error("WeSpeaker not available")
            return
        local_model_path = WESPEAKER_MODEL_DIR
        onnx_file = os.path.join(local_model_path, "voxceleb_resnet34_LM.onnx")
        if os.path.exists(onnx_file):
            try:
                self.wespeaker_model = WeSpeakerModel.Speaker(onnx_file)
                self._active_family = "wespeaker"
                logger.info("WeSpeaker model loaded")
            except Exception as e:
                logger.error(f"WeSpeaker load error: {e}")
        else:
            logger.error(f"WeSpeaker model not found at {onnx_file}")

    def _preprocess_voiceprint_audio(self, waveform):
        """Preprocess voiceprint audio: normalize, remove silence (Silero VAD)."""
        try:
            # 1. Peak normalization
            max_val = torch.max(torch.abs(waveform))
            if max_val > 0:
                waveform = waveform / max_val * AUDIO_NORMALIZE_PEAK

            if waveform.dim() == 2:
                audio_1d = waveform.squeeze(0)
            else:
                audio_1d = waveform

            # 2. Remove silence using Silero VAD (with energy fallback)
            from app.vad import remove_silence
            audio_np = audio_1d.cpu().numpy()
            speech_np = remove_silence(audio_np, sample_rate=TARGET_SAMPLE_RATE)
            if len(speech_np) > 1600:  # At least 100ms of speech
                audio_1d = torch.from_numpy(speech_np).float()
                if waveform.dim() == 2:
                    waveform = audio_1d.unsqueeze(0)
                else:
                    waveform = audio_1d

            # 3. Gentle noise floor reduction (spectral gating)
            # Use 10th percentile of frame energies as noise estimate
            if waveform.shape[-1] > 3200:
                frame_len = 400
                hop = 160
                n_frames = max(1, (waveform.shape[-1] - frame_len) // hop)
                energies = torch.stack([
                    (waveform[..., i*hop:i*hop+frame_len] ** 2).mean()
                    for i in range(n_frames)
                ])
                noise_floor = torch.quantile(energies, 0.1) * 2
                # Apply soft gate: reduce samples below noise floor by 50%
                sample_energy = waveform ** 2
                gate = torch.where(sample_energy < noise_floor,
                                   torch.tensor(0.5, device=waveform.device),
                                   torch.tensor(1.0, device=waveform.device))
                waveform = waveform * gate
                max_val = torch.max(torch.abs(waveform))
                if max_val > 0:
                    waveform = waveform / max_val * AUDIO_NORMALIZE_PEAK

            return waveform
        except Exception as e:
            logger.warning(f"Audio preprocessing error: {e}")
            return waveform

    def _get_ambient_noise(self):
        """真实环境噪声 (16kHz 1-D tensor), 按 mtime 缓存; 无文件/失败返回 None。
        峰值归一化不影响用途: 混合时按目标信噪比重新缩放。"""
        try:
            if not os.path.exists(AMBIENT_NOISE_PATH):
                return None
            mtime = os.path.getmtime(AMBIENT_NOISE_PATH)
            with self._cache_lock:
                if self._ambient_noise is not None and self._ambient_noise_ts == mtime:
                    return self._ambient_noise
            waveform = self._process_audio(open(AMBIENT_NOISE_PATH, 'rb').read())
            if waveform is None or waveform.numel() < 16000:  # 至少 1s
                return None
            noise = waveform.view(-1).clone()
            with self._cache_lock:
                self._ambient_noise = noise
                self._ambient_noise_ts = mtime
            return noise
        except Exception as e:
            logger.warning(f"ambient noise load failed: {e}")
            return None

    @staticmethod
    def _ambient_crop(noise, n):
        """从噪声里取 n 个样本的随机段; 噪声不足时循环平铺。"""
        total = noise.numel()
        if total >= n:
            start = int(torch.randint(0, total - n + 1, (1,)).item())
            return noise[start:start + n]
        return noise.repeat(n // total + 1)[:n]

    def _augment_audio(self, waveform):
        """Data augmentation: noise, speed, volume, pitch, reverb, bandlimit."""
        waveform = self._preprocess_voiceprint_audio(waveform)
        augmented = [waveform]
        try:
            # Noise: 优先真实环境噪声(识别环境采集), 无则退回合成高斯。
            # 真实噪声按语音 RMS 的比例缩放, 注册嵌入直接匹配部署噪声谱系。
            ambient = self._get_ambient_noise()
            if ambient is not None:
                speech_rms = waveform.pow(2).mean().sqrt().clamp_min(1e-4)
                for ratio in (0.05, 0.10, 0.20):
                    seg = self._ambient_crop(ambient, waveform.shape[-1])
                    seg = seg - seg.mean()
                    seg_rms = seg.pow(2).mean().sqrt().clamp_min(1e-6)
                    seg = seg * (speech_rms * ratio / seg_rms)
                    augmented.append(waveform + seg)
            else:
                for nl in [0.01, 0.02, 0.04]:
                    augmented.append(waveform + torch.randn_like(waveform) * nl)
            # Speed
            if waveform.shape[-1] > 1000:
                for factor in [0.92, 0.96, 1.04, 1.08]:
                    changed = torch.nn.functional.interpolate(
                        waveform.unsqueeze(0), scale_factor=1/factor,
                        mode='linear', align_corners=False
                    ).squeeze(0)
                    if changed.shape[-1] < waveform.shape[-1]:
                        changed = torch.nn.functional.pad(changed, (0, waveform.shape[-1] - changed.shape[-1]))
                    else:
                        changed = changed[..., :waveform.shape[-1]]
                    augmented.append(changed)
            # Volume
            for factor in [0.6, 0.8, 1.2, 1.4]:
                augmented.append(torch.clamp(waveform * factor, -1.0, 1.0))
            # Pitch (via resampling — changes pitch like playing tape faster/slower)
            if waveform.shape[-1] > 2000:
                for factor in [0.92, 1.08]:
                    target_len = int(waveform.shape[-1] / factor)
                    resampled = torch.nn.functional.interpolate(
                        waveform.unsqueeze(0), size=target_len,
                        mode='linear', align_corners=False
                    ).squeeze(0)
                    # Pad or truncate to original length
                    if resampled.shape[-1] < waveform.shape[-1]:
                        pitch_shifted = torch.nn.functional.pad(resampled, (0, waveform.shape[-1] - resampled.shape[-1]))
                    else:
                        pitch_shifted = resampled[..., :waveform.shape[-1]]
                    augmented.append(pitch_shifted)
            # Reverb
            if waveform.shape[-1] > 4000:
                for delay, decay in [(800, 0.3), (1600, 0.2)]:
                    reverb = torch.zeros_like(waveform)
                    reverb[..., delay:] = waveform[..., :-delay] * decay
                    reverb_audio = waveform + reverb
                    max_val = torch.max(torch.abs(reverb_audio))
                    if max_val > 1.0:
                        reverb_audio = reverb_audio / max_val * AUDIO_NORMALIZE_PEAK
                    augmented.append(reverb_audio)
            # Bandlimit
            if waveform.shape[-1] > 1000:
                down = torch.nn.functional.interpolate(
                    waveform.unsqueeze(0), scale_factor=0.5,
                    mode='linear', align_corners=False
                ).squeeze(0)
                bandlimited = torch.nn.functional.interpolate(
                    down.unsqueeze(0), size=waveform.shape[-1],
                    mode='linear', align_corners=False
                ).squeeze(0)
                augmented.append(bandlimited)
            # Combined
            augmented.append((waveform + torch.randn_like(waveform) * 0.015) * 0.9)
        except Exception as e:
            logger.warning(f"Augmentation error: {e}")

        is_original = [False] * len(augmented)
        is_original[0] = True
        return augmented, is_original

    def _detect_outliers(self, embeddings, threshold=2.0):
        if len(embeddings) < 4:
            return list(range(len(embeddings))), []
        similarities = []
        for i, emb_i in enumerate(embeddings):
            sims = []
            for j, emb_j in enumerate(embeddings):
                if i != j:
                    e_i = emb_i.squeeze() if emb_i.dim() > 1 else emb_i
                    e_j = emb_j.squeeze() if emb_j.dim() > 1 else emb_j
                    sim = torch.nn.functional.cosine_similarity(
                        e_i.unsqueeze(0), e_j.unsqueeze(0)
                    ).item()
                    sims.append(sim)
            similarities.append(np.mean(sims))

        mean_sim = np.mean(similarities)
        std_sim = np.std(similarities)
        valid, outliers = [], []
        for i, sim in enumerate(similarities):
            if std_sim > 0 and (sim - mean_sim) / std_sim < -threshold:
                outliers.append(i)
            else:
                valid.append(i)
        if len(valid) < len(embeddings) // 2:
            sorted_idx = np.argsort(similarities)[::-1]
            valid = sorted_idx[:len(embeddings) // 2].tolist()
            outliers = sorted_idx[len(embeddings) // 2:].tolist()
        return valid, outliers

    def _weighted_average(self, embeddings, valid_indices, is_original_list=None):
        if len(valid_indices) == 1:
            return embeddings[valid_indices[0]]
        valid_embs = [embeddings[i] for i in valid_indices]
        weights = []
        for i, emb_i in enumerate(valid_embs):
            sims = []
            for j, emb_j in enumerate(valid_embs):
                if i != j:
                    e_i = emb_i.squeeze() if emb_i.dim() > 1 else emb_i
                    e_j = emb_j.squeeze() if emb_j.dim() > 1 else emb_j
                    sim = torch.nn.functional.cosine_similarity(
                        e_i.unsqueeze(0), e_j.unsqueeze(0)
                    ).item()
                    sims.append(sim)
            weights.append(np.mean(sims))
        weights = np.array(weights)
        if is_original_list:
            for idx, is_orig in enumerate([is_original_list[i] for i in valid_indices]):
                if is_orig:
                    weights[idx] *= 2.0
        weights = np.maximum(weights, 0)
        total = weights.sum()
        weights = weights / total if total > 0 else np.ones(len(weights)) / len(weights)
        result = torch.zeros_like(valid_embs[0])
        for emb, w in zip(valid_embs, weights):
            result += emb * w
        return result

    def _atomic_save(self, tensor, path):
        """M12: 先写临时文件再原子替换, 避免并发 load 读到半截 .pt"""
        tmp = path + '.tmp'
        torch.save(tensor, tmp)
        os.replace(tmp, path)

    def _write_temp_wav(self, audio_np, sample_rate=TARGET_SAMPLE_RATE):
        """Write audio to a temp WAV file. Returns the path; caller is responsible for deleting it."""
        from scipy.io import wavfile
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            wavfile.write(tmp_path, sample_rate, (audio_np * 32767).astype(np.int16))
            return tmp_path
        except Exception:
            # Clean up on error
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise

    def _get_embedding_from_waveform(self, waveform):
        tmp_path = None
        try:
            with self._model_lock:  # H6: 族选择判断与提取原子化
                family = self._active_family
            if family == "eres2netv2":
                return self._extract_eres2netv2_embedding(waveform)
            if family == "campplus":
                return self._extract_campplus_embedding(waveform)
            if self.wespeaker_model is not None:
                audio_np = waveform.squeeze(0).cpu().numpy() if waveform.dim() == 2 else waveform.cpu().numpy()
                max_val = float(np.nanmax(np.abs(audio_np))) if audio_np.size else 0.0
                if np.isfinite(max_val) and max_val > 0:
                    audio_np = audio_np / max_val * AUDIO_NORMALIZE_PEAK
                tmp_path = self._write_temp_wav(audio_np)
                emb = self.wespeaker_model.extract_embedding(tmp_path)
                return torch.from_numpy(emb).squeeze()
        except Exception as e:
            logger.error(f"Embedding extraction error: {e}")
            return None
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception as e:
                    logger.warning(f"Failed to remove temp file {tmp_path}: {e}")

    def register_voiceprint(self, username, audio_base64_list):
        if not is_safe_username(username):
            return False, "Invalid username", None
        self.load_model()
        if not self.loaded:
            return False, "Model not initialized", None
        with self._register_lock:  # M12: 防同用户并发注册互相覆盖
            return self._register_voiceprint_locked(username, audio_base64_list)

    def _register_voiceprint_locked(self, username, audio_base64_list):
        original_embs, all_embs, is_orig_flags = [], [], []
        audio_durations = []
        aug_count = 0
        try:
            for b64 in audio_base64_list:
                audio_data = base64.b64decode(b64)
                waveform = self._process_audio(audio_data)
                if waveform is not None:
                    orig_emb = self._get_embedding_from_waveform(waveform)
                    if orig_emb is not None:
                        original_embs.append(orig_emb)
                        audio_durations.append(waveform.shape[-1] / TARGET_SAMPLE_RATE)
                    aug_waveforms, orig_flags = self._augment_audio(waveform)
                    for i, aw in enumerate(aug_waveforms):
                        emb = self._get_embedding_from_waveform(aw)
                        if emb is not None:
                            all_embs.append(emb)
                            is_orig_flags.append(orig_flags[i])
                            aug_count += 1
            if not all_embs:
                return False, "No valid audio processed", None
            valid_idx, outlier_idx = self._detect_outliers(all_embs)
            final_emb = self._weighted_average(all_embs, valid_idx, is_orig_flags)
            quality = self._check_quality(original_embs, audio_durations)
            # 混淆拒绝门(可分边距): 注册无既有池, 用同批样本留一法估 genuine
            reject = self._confusion_reject(username, original_embs)
            if reject:
                return False, (f"注册已拒绝：{reject}。请更换明显不同的语音素材"
                               f"（不同的人或音色）重新录制，或与其合并为同一用户"), None
            save_path = self._vp_path(username)
            # 多嵌入存档: 第0行质心 + 逐原始样本嵌入 (识别取最高分, 见 identify_speaker);
            # 行带时长标签 (第0行质心=None 域中性), 识别按语句时长选同域行
            if original_embs:
                sample_rows = torch.stack([e.squeeze() for e in original_embs])
            else:
                sample_rows = torch.empty(0, final_emb.shape[0])
            stacked = torch.cat([final_emb.view(1, -1), sample_rows])[:1 + VP_STORED_SAMPLES_MAX]
            row_durations = [None] + audio_durations[:stacked.shape[0] - 1]
            self._save_voiceprint(stacked, row_durations, save_path)
            metadata = {
                "file_path": save_path,
                "registered_at": datetime.now(timezone.utc).isoformat(),
                "quality_score": quality['score'],
                "version": "2.5-pro",
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "training_samples": len(audio_base64_list),
                "augmented_samples": aug_count,
                "valid_samples": len(valid_idx),
                "outliers_removed": len(outlier_idx),
                "status": "active",
                "training_method": "professional",
                "voiceprint_model": self._active_family
            }
            # 混淆预警: 与其他注册用户质心交叉相似度过高时提示(不阻断)
            confusion = self._confusion_warning(username, final_emb)
            if confusion:
                metadata["confusion_warning"] = confusion
                logger.warning(f"[注册] 用户 {username}: {confusion}")
            if self._user_manager:
                # Ensure user exists in database before saving metadata
                details = self._user_manager.get_user_details(username)
                if details is None:
                    from app import storage
                    storage.add_user(username)
                self._user_manager.update_voiceprint_metadata(username, metadata)
            self._save_train_samples(username, audio_base64_list, "register")
            self.invalidate_embedding_cache(username)
            return True, "Voiceprint registered", metadata
        except Exception as e:
            logger.error(f"Registration error: {e}")
            import traceback; traceback.print_exc()
            return False, "注册失败，请查看服务器日志", None

    def update_voiceprint(self, username, audio_base64_list, method="enhance"):
        if not is_safe_username(username):
            return False, "Invalid username", None
        self.load_model()
        if not self.loaded:
            return False, "Model not initialized", None
        save_path = self._vp_path(username)
        if not os.path.exists(save_path):
            return False, "Voiceprint not found for current model (register first)", None
        with self._register_lock:  # M12: 与注册互斥, 防读旧嵌入互相覆盖
            return self._update_voiceprint_locked(username, audio_base64_list, save_path, method)

    def _update_voiceprint_locked(self, username, audio_base64_list, save_path,
                                  method="enhance"):
        try:
            existing, prev_durs = self._load_voiceprint(save_path)
            centroid = existing[0]
            if existing.shape[0] > 1:
                prev_samples = existing[1:]
                prev_durs = prev_durs[1:]
            else:
                prev_samples = torch.empty(0, existing.shape[1])
                prev_durs = []
            new_embs, new_durs = [], []
            for b64 in audio_base64_list:
                audio_data = base64.b64decode(b64)
                waveform = self._process_audio(audio_data)
                if waveform is not None:
                    max_val = torch.max(torch.abs(waveform))
                    if max_val > 0:
                        waveform = waveform / max_val * AUDIO_NORMALIZE_PEAK
                    with torch.no_grad():
                        emb = self._get_embedding_from_waveform(waveform)
                        if emb is not None:
                            new_embs.append(emb.squeeze())
                            new_durs.append(waveform.shape[-1] / TARGET_SAMPLE_RATE)
            if not new_embs:
                return False, "No valid audio processed", None
            # 离群剔除: 与注册同口径的组内互比 (样本<4 条时不剔除)
            valid_idx, _ = self._detect_outliers(new_embs)
            kept = [new_embs[i] for i in valid_idx]
            if not kept:
                return False, "No valid audio processed", None
            # 安全门: 新嵌入与现有质心平均余弦过低 → 疑非本人/坏音频, 拒绝合并
            sims = [torch.nn.functional.cosine_similarity(
                e.view(1, -1), centroid.view(1, -1)).item() for e in kept]
            mean_sim = float(np.mean(sims))
            if mean_sim < ENHANCE_MIN_CENTROID_SIM:
                return False, (f"增强音频与已注册声纹差异过大（平均相似度 {mean_sim:.2f}），"
                               f"已拒绝合并。请确认是本人语音；若换了录音设备/环境，建议重新注册"), None
            # EMA 固定占比: 新数据恒占 ENHANCE_NEW_SHARE。旧逻辑按"累计嵌入数"加权
            # 旧质心, 且 training_samples/augmented_samples 双计数使该权重逐轮近倍增,
            # 新数据影响 1.7%→0.85%→0.43% 递减, 增强数轮后近乎无效。
            new_mean = torch.stack(kept).mean(dim=0)
            updated = centroid * (1.0 - ENHANCE_NEW_SHARE) + new_mean * ENHANCE_NEW_SHARE
            # 混淆拒绝门(可分边距): 新素材对自己既有池的得分, 必须显著高于
            # 对其他用户声纹池的得分 —— 边距不足说明素材会互相吞并, 拒绝合并
            own_pool = (torch.cat([centroid.view(1, -1), prev_samples])
                        if prev_samples.numel() else centroid.view(1, -1))
            reject = self._confusion_reject(username, kept, own_pool=own_pool)
            if reject:
                return False, (f"增强已拒绝：{reject}。请为该用户更换明显不同的语音素材"
                               f"重录（不同的人或音色），或与其合并为同一用户"), None
            # 逐样本留档 (短/长域分桶 FIFO: 新行只挤同域旧行, 两类素材互不挤占)
            kept_durs = [new_durs[i] for i in valid_idx]
            rows, durs = self._merge_sample_rows(prev_samples, prev_durs, kept, kept_durs)
            stacked = torch.cat([updated.view(1, -1), torch.stack(rows)])
            self._save_voiceprint(stacked, [None] + durs, save_path)
            old_meta = self.get_status(username)
            old_version = old_meta.get('version', '1.0') if old_meta else '1.0'
            total = ((old_meta.get('training_samples', 0) or 0) if old_meta else 0) + len(kept)
            parts = old_version.replace('-pro', '').split('.')
            try:
                new_ver = f"{parts[0]}.{int(parts[1]) + 1}-pro"
            except (ValueError, IndexError):
                new_ver = f"{old_version}.1"
            quality = self._check_quality(kept)
            metadata = {
                "file_path": save_path,
                "registered_at": old_meta.get('registered_at') if old_meta else datetime.now(timezone.utc).isoformat(),
                "quality_score": quality['score'],
                "version": new_ver,
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "training_samples": total,
                "augmented_samples": total,   # 仅供参考展示; EMA 合并不再依赖计数
                "status": "active",
                "training_method": "enhanced",
                "last_enhance_similarity": round(mean_sim, 4)
            }
            if self._user_manager:
                self._user_manager.update_voiceprint_metadata(username, metadata)
            self._save_train_samples(username, audio_base64_list, method)
            self.invalidate_embedding_cache(username)
            return True, "Voiceprint updated", metadata
        except Exception as e:
            logger.error(f"Update error: {e}")
            import traceback; traceback.print_exc()
            return False, "增强失败，请查看服务器日志", None

    def _confusion_warning(self, username, centroid):
        """④ 混淆预警: 新质心与其他用户质心交叉相似度 ≥ CONFUSION_WARN_SIM
        时返回告警文本 (易混淆用户对, 建议差异化样本或调高阈值)。"""
        if self._user_manager is None or centroid is None:
            return None
        best_name, best_sim = None, 0.0
        for other in self._user_manager.get_users():
            if other == username:
                continue
            reg = self._get_cached_embedding(other)
            if reg is None:
                continue
            c = self._as_stacked(reg)[0]
            s = torch.nn.functional.cosine_similarity(
                centroid.view(1, -1), c.view(1, -1)).item()
            if s > best_sim:
                best_name, best_sim = other, s
        if best_name and best_sim >= CONFUSION_WARN_SIM:
            return (f"新声纹与「{best_name}」相似度 {best_sim:.2f}，两人可能互相混淆——"
                    f"建议追加差异化样本（换内容/语气），或适当调高相似度阈值")
        return None

    def _confusion_reject(self, username, new_rows, own_pool=None):
        """混淆拒绝门(可分边距版): 对新素材每一行计算
        genuine(对自己声纹池的最高分; 注册时无既有池, 用同批其它行留一法)
        与 impostor(对其他用户全部行+质心的最高分), 平均边距
        < CONFUSION_MIN_MARGIN 时拒绝。

        质心相似度不是可分性的可靠判据: 实测质心 0.70 的两个不同人,
        逐样本+分域打分的运行时边距可达 0.3 (必须放行); 真正同一音源
        的素材边距≈0 (必须拒绝)。旧版按质心硬线会误杀合法的相近声音注册。"""
        if (self._user_manager is None or new_rows is None
                or len(new_rows) == 0):
            return None
        own = torch.nn.functional.normalize(
            torch.stack([r.squeeze() if r.dim() > 1 else r for r in new_rows]), dim=1)
        if own_pool is not None:
            pool = torch.nn.functional.normalize(self._as_stacked(own_pool), dim=1)
            genuine = (own @ pool.T).max(dim=1).values
        else:
            sims_own = own @ own.T
            if sims_own.shape[0] < 2:
                return None
            off = sims_own.clone()
            off.fill_diagonal_(-1.0)
            genuine = off.max(dim=1).values
        per_user = {}
        for other in self._user_manager.get_users():
            if other == username:
                continue
            reg = self._get_cached_embedding(other)
            if reg is None:
                continue
            o_n = torch.nn.functional.normalize(self._as_stacked(reg), dim=1)
            imp = (own @ o_n.T).max(dim=1).values
            # 逐用户取平均边距: 任一已有用户的边距不足即构成混淆,
            # 不能跨用户取平均 (安全用户会稀释危险对的负边距)
            per_user[other] = float(np.mean((genuine - imp).tolist()))
        if per_user:
            worst_name, worst_margin = min(per_user.items(), key=lambda kv: kv[1])
            if worst_margin < CONFUSION_MIN_MARGIN:
                return (f"新素材与用户「{worst_name}」的声纹不可分（可分边距 "
                        f"{worst_margin:.2f} < {CONFUSION_MIN_MARGIN}），"
                        f"两者会互相吞并对方的高分")
        return None

    # --- 稿件增强: 上传完整长录音, 自动切分训练并留档 ---

    def _split_manuscript(self, waveform, target_s=12.0, max_s=15.0, min_s=6.0,
                          gap_merge_s=0.4, pack_gap_max_s=2.0, max_chunks=12):
        """把长录音切成适合声纹训练的段落。

        Silero VAD 找语音段 → 相邻间隙 < gap_merge_s 的合并为"话语组" →
        贪心打包连续话语组到 [min_s, max_s] 时长区间 (段内自然停顿保留,
        间隙超过 pack_gap_max_s 不打包, 防止静音主导的切片); 单组超长
        (连续独白) 按 max_s 硬切。返回 1-D numpy 切片列表 (原始音频, 不拼接)。
        """
        audio = (waveform.squeeze(0) if waveform.dim() == 2 else waveform).cpu().numpy()
        sr = TARGET_SAMPLE_RATE
        if len(audio) < min_s * sr:
            return []
        from app.vad import get_speech_segments
        try:
            segs = get_speech_segments(audio, sr)
        except Exception as e:
            logger.warning(f"manuscript VAD failed: {e}")
            return []
        if not segs:
            return []
        groups = []
        for s in segs:
            if groups and s['start'] - groups[-1]['end'] < gap_merge_s * sr:
                groups[-1]['end'] = max(groups[-1]['end'], s['end'])
            else:
                groups.append({'start': s['start'], 'end': s['end']})
        chunks = []
        cur = None
        for g in groups:
            glen = (g['end'] - g['start']) / sr
            if glen > max_s:
                # 连续独白无自然断点: 关闭进行中的块后按 max_s 硬切
                if cur:
                    chunks.append(cur)
                    cur = None
                pos = g['start']
                while pos < g['end']:
                    end = min(pos + int(max_s * sr), g['end'])
                    if (end - pos) / sr >= min_s or pos == g['start']:
                        chunks.append({'start': pos, 'end': end})
                    pos = end
                continue
            if cur is None:
                cur = {'start': g['start'], 'end': g['end']}
            elif (g['start'] - cur['end']) / sr > pack_gap_max_s:
                chunks.append(cur)   # 间隙太长, 静音会主导切片
                cur = {'start': g['start'], 'end': g['end']}
            elif (g['end'] - cur['start']) / sr <= max_s:
                cur['end'] = g['end']
            else:
                chunks.append(cur)
                cur = {'start': g['start'], 'end': g['end']}
        if cur:
            chunks.append(cur)
        out = [np.ascontiguousarray(audio[c['start']:c['end']])
               for c in chunks if (c['end'] - c['start']) / sr >= min_s]
        return out[:max_chunks]

    def enhance_from_manuscript(self, username, audio_bytes, source_name=None):
        """完整稿件录音增强: 服务端 VAD 切分为训练段 → 加权合并进声纹 →
        切片 WAV 留档 (train_samples/<user>_<ts>/, meta.method='manuscript')。

        复用 update_voiceprint 的合并数学与留档管线, 保证与逐条增强同权。
        """
        if not is_safe_username(username):
            return False, "Invalid username", None
        save_path = self._vp_path(username)
        if not os.path.exists(save_path):
            return False, "该用户在当前模型上尚无声纹，请先注册再用稿件增强", None
        waveform = self._process_audio(audio_bytes)
        if waveform is None:
            return False, "音频解码失败（支持 WAV/MP3/M4A/OGG/FLAC/WEBM）", None
        chunks = self._split_manuscript(waveform)
        if not chunks:
            return False, "未切分出有效语音段（录音太短或基本无语音，段落需 ≥6 秒）", None
        from scipy.io import wavfile
        b64_list = []
        for c in chunks:
            buf = io.BytesIO()
            wavfile.write(buf, TARGET_SAMPLE_RATE,
                          (np.clip(c, -1.0, 1.0) * 32767).astype(np.int16))
            b64_list.append(base64.b64encode(buf.getvalue()).decode('ascii'))
        speech_s = sum(len(c) for c in chunks) / TARGET_SAMPLE_RATE
        ok, msg, meta = self.update_voiceprint(username, b64_list, method="manuscript")
        if ok:
            logger.info(f"manuscript enhance {username}: {len(chunks)} chunks, "
                        f"{speech_s:.0f}s speech, source={source_name or 'unnamed'}")
            msg = (f"稿件增强完成：切分 {len(chunks)} 段（有效语音约 {speech_s:.0f} 秒），"
                   f"已合并进声纹，切片已留档")
        return ok, msg, meta

    def register_from_manuscript(self, username, audio_bytes, source_name=None):
        """完整稿件录音注册: 服务端 VAD 切分为训练段 → 标准注册管线
        (增强 + 离群剔除 + 质心/逐样本堆叠存档) → 切片 WAV 留档。

        与 enhance_from_manuscript 同一套切分; 已有该模型声纹时拒绝,
        引导走稿件增强 (注册会整体覆盖)。"""
        if not is_safe_username(username):
            return False, "Invalid username", None
        save_path = self._vp_path(username)
        if os.path.exists(save_path):
            return False, "该用户在当前模型上已有声纹，请使用「完整稿件增强」追加训练（注册会整体覆盖）", None
        waveform = self._process_audio(audio_bytes)
        if waveform is None:
            return False, "音频解码失败（支持 WAV/MP3/M4A/OGG/FLAC/WEBM）", None
        chunks = self._split_manuscript(waveform)
        if not chunks:
            return False, "未切分出有效语音段（录音太短或基本无语音，段落需 ≥6 秒）", None
        from scipy.io import wavfile
        b64_list = []
        for c in chunks:
            buf = io.BytesIO()
            wavfile.write(buf, TARGET_SAMPLE_RATE,
                          (np.clip(c, -1.0, 1.0) * 32767).astype(np.int16))
            b64_list.append(base64.b64encode(buf.getvalue()).decode('ascii'))
        speech_s = sum(len(c) for c in chunks) / TARGET_SAMPLE_RATE
        ok, msg, meta = self.register_voiceprint(username, b64_list)
        if ok:
            logger.info(f"manuscript register {username}: {len(chunks)} chunks, "
                        f"{speech_s:.0f}s speech, source={source_name or 'unnamed'}")
            msg = (f"稿件注册完成：切分 {len(chunks)} 段（有效语音约 {speech_s:.0f} 秒），"
                   f"已训练声纹，切片已留档")
        return ok, msg, meta

    def delete_voiceprint(self, username, model_id=None):
        """Delete voiceprint(s). model_id=None deletes ALL models for the user;
        otherwise only <username>__<model_id>.pt is removed."""
        if not is_safe_username(username):
            return False, "Invalid username"
        if model_id is not None and model_id not in self.AVAILABLE_MODELS:
            return False, f"Unknown model: {model_id}"
        try:
            if model_id:
                targets = [os.path.join('data/voiceprints', f'{username}__{model_id}.pt')]
            else:
                targets = (glob.glob(os.path.join('data/voiceprints', f'{username}.pt'))
                           + glob.glob(os.path.join('data/voiceprints', f'{username}__*.pt')))
            removed = False
            for path in targets:
                if os.path.exists(path):
                    os.remove(path)
                    removed = True
            if not removed:
                return False, "Voiceprint not found"
            self.invalidate_embedding_cache(username)
            remaining = self.get_registered_models(username)
            if self._user_manager:
                if not remaining:
                    self._user_manager.update_voiceprint_metadata(username, None)
                elif model_id:
                    # 若删掉的是元数据描述的那份，把元数据指到仍存在的模型
                    meta = self.get_status(username) or {}
                    if meta.get('voiceprint_model') == model_id:
                        meta['voiceprint_model'] = remaining[0]
                        meta['file_path'] = self._vp_path(username, remaining[0])
                        self._user_manager.update_voiceprint_metadata(username, meta)
            label = f" ({model_id})" if model_id else " (all models)"
            return True, f"Voiceprint deleted{label}"
        except Exception as e:
            return False, str(e)

    def check_quality(self, username):
        if not is_safe_username(username):
            return None, "Invalid username"
        if not self.get_registered_models(username):
            return None, "Voiceprint not found"
        try:
            meta = self.get_status(username)
            score = meta.get('quality_score', 0) if meta else 0
            if score >= 80:
                level, color = "优质", "green"
            elif score >= 60:
                level, color = "良好", "yellow"
            elif score >= 40:
                level, color = "一般", "orange"
            else:
                level, color = "较差", "red"
            return {
                "username": username, "quality_score": score,
                "level": level, "color": color,
                "training_samples": meta.get('training_samples', 0) if meta else 0,
                "version": meta.get('version', 'N/A') if meta else 'N/A',
                "last_updated": meta.get('last_updated', 'N/A') if meta else 'N/A'
            }, "Success"
        except Exception as e:
            return None, str(e)

    def get_status(self, username):
        if self._user_manager is None:
            return None
        details = self._user_manager.get_user_details(username)
        return details.get('voiceprints') if details else None

    def _get_cached_voiceprint(self, username):
        """Load (stacked, row_durations) from cache or disk (with mtime check)."""
        if not is_safe_username(username):
            return None
        save_path = self._vp_path(username)
        if not os.path.exists(save_path):
            with self._cache_lock:
                self._embedding_cache.pop(username, None)
                self._embedding_cache_ts.pop(username, None)
            return None
        try:
            mtime = os.path.getmtime(save_path)
            with self._cache_lock:
                if username in self._embedding_cache and self._embedding_cache_ts.get(username) == mtime:
                    return self._embedding_cache[username]

            # Load outside lock to avoid blocking
            vp = self._load_voiceprint(save_path)

            with self._cache_lock:
                self._embedding_cache[username] = vp
                self._embedding_cache_ts[username] = mtime

            return vp
        except Exception as e:
            logger.error(f"Cache load error for {username}: {e}")
            return None

    def _get_cached_embedding(self, username):
        """Stacked matrix only (centroid + per-sample rows); see _get_cached_voiceprint."""
        vp = self._get_cached_voiceprint(username)
        return vp[0] if vp is not None else None

    def invalidate_embedding_cache(self, username=None):
        """Clear embedding cache for a user (or all users)."""
        with self._cache_lock:
            if username:
                self._embedding_cache.pop(username, None)
                self._embedding_cache_ts.pop(username, None)
            else:
                self._embedding_cache.clear()
                self._embedding_cache_ts.clear()

    def extract_embedding(self, waveform, trim_silence=True):
        """Public runtime embedding entry (listen_manager / test paths).

        Deliberately NO preprocessing here. VAD trimming before extraction
        was measured (2026-09, using enrolled users' training samples vs
        stored centroids) to be neutral-to-harmful: the FBank frontend's
        per-utterance CMVN makes any trim shift feature statistics in an
        audio-dependent direction, and splice-concatenation measurably
        distorts short segments. Peak normalization already happens in
        _process_audio / callers. If you revisit this, back the change
        with a same-vs-centroid backtest first.
        """
        return self._get_embedding_from_waveform(waveform)

    def identify_from_audio(self, audio_bytes):
        """Identify the speaker from raw audio bytes. Pure test path — no
        prompt matching, no IR/PPT actions. Returns (user|None, score)."""
        if self._manual_unloaded:
            return None, None  # 手动卸载状态由调用方提示
        if not self.loaded:
            self.load_model()  # 显式测试动作，允许自动装载
        waveform = self._process_audio(audio_bytes)
        if waveform is None:
            return None, None
        embedding = self.extract_embedding(waveform)
        if embedding is None:
            return None, None
        return self.identify_speaker(embedding, threshold=self._test_threshold)

    def verify_speaker(self, username, embedding, threshold=0.5):
        reg = self._get_cached_embedding(username)
        if reg is None:
            return False, 0.0
        try:
            if embedding.dim() > 1:
                embedding = embedding.squeeze()
            reg = self._as_stacked(reg)
            if embedding.shape[0] != reg.shape[-1]:
                logger.warning(f"Dimension mismatch for {username}: "
                               f"model({embedding.shape[0]}) vs stored({reg.shape[-1]}), "
                               f"please re-register voiceprint")
                return False, 0.0
            # 多嵌入: 对质心与逐样本嵌入取最高分
            scores = torch.nn.functional.cosine_similarity(
                embedding.view(1, -1), reg, dim=1)
            score = float(scores.max().item())
            return score >= threshold, score
        except Exception as e:
            logger.error(f"Verify error: {e}")
            return False, 0.0

    def identify_speaker(self, embedding, threshold=0.5, return_scores=False,
                         utterance_s=None, candidate_users=None):
        """Identify speaker against all registered users.

        多嵌入打分: 每用户得分 = max(对质心, 对同域逐样本嵌入) —— 短指令嵌入
        天然偏离长句平均质心, 逐样本命中能显著抬升本人分(实测 +0.06~+0.13)
        而冒充者分基本不变。

        utterance_s: 本次语句时长(秒)。逐样本行带时长标签时, 只与同域行
        (<VP_ROW_DOMAIN_SHORT_S 为短口令域, 其余为长段域) 比较 —— 长段朗读
        素材与短口令素材互为异域, 跨域比较会把两类素材的分数搅在一起;
        质心行恒参与。无时长标签的旧档行全部兼容。utterance_s=None 时与
        旧行为一致 (全部行参与)。

        Accept requires BOTH:
        - absolute gate: best raw cosine >= threshold (runtime-tunable slider)
        - relative gate (AS-Norm): best score must lead the other users'
          mean by ASNORM_Z_THRESHOLD sigmas. Skipped when fewer than
          ASNORM_MIN_USERS users are registered (no cohort contrast).

        Returns (user|None, best_raw_score[, raw_scores_dict]).
        """
        best_user, best_score = None, 0.0
        if self._user_manager is None:
            return (best_user, best_score, {}) if return_scores else (best_user, best_score)

        users = self._user_manager.get_users()
        if candidate_users:
            allowed_set = set(candidate_users)
            users = [u for u in users if u in allowed_set]
        if not users:
            return (best_user, best_score, {}) if return_scores else (best_user, best_score)

        if embedding.dim() > 1:
            embedding = embedding.squeeze()

        # Collect stacked embeddings per user (skip users without registration)
        names, rows_list, counts, durs_list = [], [], [], []
        for username in users:
            vp = self._get_cached_voiceprint(username)
            if vp is None:
                continue
            reg = self._as_stacked(vp[0])
            names.append(username)
            rows_list.append(reg)
            counts.append(reg.shape[0])
            durs_list.append(vp[1])

        if not names:
            return (best_user, best_score, {}) if return_scores else (best_user, best_score)

        matrix = torch.cat(rows_list)                      # (ΣK, D)
        norm = torch.nn.functional.normalize(matrix, dim=1)
        emb_n = torch.nn.functional.normalize(embedding, dim=0)
        all_scores = norm @ emb_n                          # (ΣK,) 单次矩阵乘
        # 每用户取其全部行(质心+样本)的最高分; offsets 记录各用户行块起点
        raw_scores, offsets = {}, []
        offset = 0
        for i, (name, cnt) in enumerate(zip(names, counts)):
            seg = all_scores[offset:offset + cnt]
            durs = durs_list[i]
            if utterance_s is not None and any(d is not None for d in durs):
                # 域感知: 只取与本次语句同时长的样本行 (质心行 None 恒兼容);
                # 无同域样本行时退回质心
                q_short = utterance_s < VP_ROW_DOMAIN_SHORT_S
                idxs = [j for j, d in enumerate(durs)
                        if d is None or ((d < VP_ROW_DOMAIN_SHORT_S) == q_short)]
                raw_scores[name] = (float(seg[idxs].max().item()) if idxs
                                    else float(seg[0].item()))
            else:
                raw_scores[name] = float(seg.max().item())
            offsets.append(offset)
            offset += cnt

        best_user_name = max(raw_scores, key=raw_scores.get)
        best_score = raw_scores[best_user_name]

        accepted = best_score >= threshold
        if accepted and len(names) >= ASNORM_MIN_USERS:
            cohort = [s for u, s in raw_scores.items() if u != best_user_name]
            mu = float(np.mean(cohort))
            sd = float(np.std(cohort))
            if ASNORM_PRIOR_STRENGTH > 0:
                # 小 cohort 的均值/方差估计噪声大 (3~5 人), 用注册嵌入间的
                # 互 impostor 分布做收缩稳定: 先验 = 本人注册嵌入对其他用户
                # 注册嵌入的最高相似度集合, 与运行时 cohort 同构且不受
                # 当前语音抖动影响。ΣK 仅几十行, 互相似矩阵开销可忽略。
                cross = norm @ norm.T                        # (ΣK, ΣK)
                b0 = offsets[names.index(best_user_name)]
                b_cnt = counts[names.index(best_user_name)]
                pri = []
                for i, (name, cnt) in enumerate(zip(names, counts)):
                    if name != best_user_name:
                        pri.append(float(cross[b0:b0 + b_cnt,
                                               offsets[i]:offsets[i] + cnt].max().item()))
                if pri:
                    k0 = ASNORM_PRIOR_STRENGTH
                    n = len(cohort)
                    mu = (n * mu + k0 * float(np.mean(pri))) / (n + k0)
                    sd = (n * sd + k0 * float(np.std(pri))) / (n + k0)
            if sd > 1e-4:
                z = (best_score - mu) / sd
                if z < ASNORM_Z_THRESHOLD:
                    runner = max(((u, s) for u, s in raw_scores.items() if u != best_user_name),
                                 key=lambda kv: kv[1], default=(None, 0.0))
                    if AS_NORM_HARD_GATE:
                        accepted = False
                        logger.info(
                            f"AS-Norm rejected {best_user_name}: raw={best_score:.4f} "
                            f"z={z:+.2f} < {ASNORM_Z_THRESHOLD} (cohort mean {mu:.3f}, sd {sd:.3f})")
                    else:
                        # 软模式: 近平手不整句拒绝, 按最高置信归属 —— 音色接近的
                        # 用户对若硬拒绝, 后注册一方会完全不可用。第二名信息记
                        # 入日志便于观察误归属。
                        logger.info(
                            f"AS-Norm near-tie (soft): {best_user_name} raw={best_score:.4f} "
                            f"z={z:+.2f} < {ASNORM_Z_THRESHOLD}, runner-up "
                            f"{runner[0]}:{runner[1]:.4f} — 按最高置信归属")

        result_user = best_user_name if accepted else None
        result = (result_user, best_score, raw_scores) if return_scores else (result_user, best_score)
        return result

    def _save_train_samples(self, username, audio_base64_list, method="register"):
        """Save training audio samples to train_samples/<username>_<timestamp>/"""
        if not is_safe_username(username):
            return None
        try:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            folder_name = f"{username}_{ts}"
            save_dir = os.path.join('data/train_samples', folder_name)
            os.makedirs(save_dir, exist_ok=True)
            for i, b64 in enumerate(audio_base64_list):
                audio_data = base64.b64decode(b64)
                wav_path = os.path.join(save_dir, f"sample_{i+1}.wav")
                self._save_wav(audio_data, wav_path)
            # Write metadata
            meta_path = os.path.join(save_dir, "meta.json")
            meta = {
                "username": username,
                "timestamp": ts,
                "method": method,
                "sample_count": len(audio_base64_list),
            }
            with open(meta_path, 'w', encoding='utf-8') as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved {len(audio_base64_list)} samples to {save_dir}")
            self._prune_train_samples(username)
            return save_dir
        except Exception as e:
            logger.warning(f"Failed to save train samples: {e}")
            return None

    def _prune_train_samples(self, username, keep=None):
        """M5: 每用户只保留最近 N 个训练备份目录, 防磁盘无限增长。"""
        from app.config import TRAIN_SAMPLE_SESSIONS_PER_USER
        keep = keep or TRAIN_SAMPLE_SESSIONS_PER_USER
        vp_dir = 'data/train_samples'
        if not os.path.isdir(vp_dir):
            return
        sessions = sorted(
            d for d in os.listdir(vp_dir)
            if d.startswith(f'{username}_') and os.path.isdir(os.path.join(vp_dir, d)))
        for old_dir in sessions[:-keep]:
            try:
                import shutil
                shutil.rmtree(os.path.join(vp_dir, old_dir))
                logger.info(f"Pruned old train samples: {old_dir}")
            except OSError as e:
                logger.warning(f"Failed to prune {old_dir}: {e}")

    def _save_wav(self, audio_data, path):
        """Decode audio bytes and save as 16kHz mono WAV."""
        waveform = self._process_audio(audio_data)
        if waveform is not None:
            audio_np = waveform.squeeze().cpu().numpy()
            from scipy.io import wavfile
            wavfile.write(path, TARGET_SAMPLE_RATE, (audio_np * 32767).astype(np.int16))
        else:
            # Fallback: save raw bytes as-is (might be webm/opus)
            with open(path, 'wb') as f:
                f.write(audio_data)

    def _process_audio(self, audio_data):
        """Load audio bytes -> waveform tensor at 16kHz."""
        try:
            audio_io = io.BytesIO(audio_data)
            waveform, sr = torchaudio.load(audio_io)
        except Exception:
            try:
                import soundfile as sf
                audio_io = io.BytesIO(audio_data)
                data, sr = sf.read(audio_io)
                waveform = torch.from_numpy(data).float()
                if waveform.dim() == 1:
                    waveform = waveform.unsqueeze(0)
            except Exception:
                # libsndfile/torchaudio 不支持 m4a/aac 等容器: 回退 PyAV 解码。
                # 绝不能直接落到裸 int16 解释——那会把压缩字节当 PCM 静默产生垃圾。
                try:
                    audio_io = io.BytesIO(audio_data)
                    waveform = self._decode_with_av(audio_io)
                    sr = TARGET_SAMPLE_RATE
                except Exception:
                    try:
                        audio_io = io.BytesIO(audio_data)
                        data = np.frombuffer(audio_io.read(), dtype=np.int16).astype(np.float32) / 32768.0
                        sr = TARGET_SAMPLE_RATE
                        waveform = torch.from_numpy(data).unsqueeze(0)
                    except Exception:
                        return None
        if sr != TARGET_SAMPLE_RATE:
            waveform = torchaudio.transforms.Resample(sr, TARGET_SAMPLE_RATE)(waveform)
        if waveform.shape[0] > 1:
            waveform = waveform.mean(dim=0, keepdim=True)
        max_val = torch.max(torch.abs(waveform))
        if max_val > 0:
            waveform = waveform / max_val * AUDIO_NORMALIZE_PEAK
        return waveform

    @staticmethod
    def _decode_with_av(stream, target_sr=TARGET_SAMPLE_RATE):
        """PyAV 解码任意容器/编码 (m4a/aac/mp3/ogg/...) → mono torch (1,N) @16k。"""
        import av
        container = av.open(stream)
        stream_a = next(s for s in container.streams if s.type == 'audio')
        rs = av.AudioResampler(format='s16', layout='mono', rate=target_sr)
        parts = []
        for packet in container.demux(stream_a):
            for frame in packet.decode():
                for f in (rs.resample(frame) or []):
                    parts.append(f.to_ndarray().reshape(-1))
        container.close()
        if not parts:
            raise ValueError('no audio frames decoded')
        audio = np.concatenate(parts).astype(np.float32) / 32768.0
        return torch.from_numpy(audio).unsqueeze(0)

    def _check_quality(self, embeddings, audio_durations=None):
        if len(embeddings) < 2:
            return {"score": 50, "consistency": "unknown", "message": "Not enough samples"}
        sims = []
        for i in range(len(embeddings)):
            for j in range(i + 1, len(embeddings)):
                e_i = embeddings[i].squeeze()
                e_j = embeddings[j].squeeze()
                sim = torch.nn.functional.cosine_similarity(
                    e_i.unsqueeze(0), e_j.unsqueeze(0)
                ).item()
                sims.append(sim)
        avg_sim = np.mean(sims)
        min_sim = np.min(sims)
        std_sim = np.std(sims) if len(sims) > 1 else 0

        # Composite score: consistency (0-70) + stability bonus (0-20) + duration bonus (0-10)
        consistency_score = min(avg_sim * 70, 70)
        stability_bonus = max(0, 20 - std_sim * 100)  # Lower variance = higher bonus
        duration_bonus = 0
        if audio_durations:
            min_dur = min(audio_durations)
            if min_dur >= 5.0:
                duration_bonus = 10
            elif min_dur >= 3.0:
                duration_bonus = 7
            elif min_dur >= 1.5:
                duration_bonus = 4

        score = int(min(consistency_score + stability_bonus + duration_bonus, 100))
        return {
            "score": score,
            "avg_similarity": round(avg_sim, 4),
            "min_similarity": round(min_sim, 4),
            "std_similarity": round(std_sim, 4),
            "sample_count": len(embeddings),
            "consistency": "high" if avg_sim > 0.8 else "medium" if avg_sim > 0.6 else "low"
        }
