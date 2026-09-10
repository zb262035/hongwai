#!/usr/bin/env python
"""Test offline loading of all models."""
import os
from _bootstrap import ensure_project_root
ensure_project_root()
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
os.environ['TORCH_HOME'] = '/dev/null'  # Block torch hub cache access
import time
import numpy as np

print("=== Offline Model Loading Test ===\n")

# 1. Silero VAD
print("[1] Silero VAD (local JIT)...")
t0 = time.perf_counter()
from app.vad import is_speech
dummy = np.random.randn(16000).astype(np.float32) * 0.01
r = is_speech(dummy, sample_rate=16000)
t1 = time.perf_counter()
print(f"    Load + first inference: {(t1-t0)*1000:.0f}ms, result={r}")
t2 = time.perf_counter()
r2 = is_speech(dummy, sample_rate=16000)
t3 = time.perf_counter()
print(f"    Second inference: {(t3-t2)*1000:.0f}ms")

# 2. Voiceprint model (CAM++ with WeSpeaker fallback)
print("\n[2] Voiceprint model (CAM++ with WeSpeaker fallback)...")
t4 = time.perf_counter()
from app.managers.voiceprint_manager import VoiceprintManager
vp = VoiceprintManager(user_manager=None)
vp.load_model()
t5 = time.perf_counter()
active_vp = "campplus" if vp.campplus_model is not None else "wespeaker" if vp.wespeaker_model is not None else None
print(f"    Load: {(t5-t4)*1000:.0f}ms, active={active_vp}")

if active_vp:
    import torch
    w = torch.randn(1, 16000)
    t6 = time.perf_counter()
    vp._get_embedding_from_waveform(w)
    t7 = time.perf_counter()
    print(f"    First inference: {(t7-t6)*1000:.0f}ms")

# 3. SenseVoice ASR
print("\n[3] SenseVoice ASR (local ONNX)...")
t8 = time.perf_counter()
from app.managers.listen_manager import ListenManager
lm = ListenManager(None, vp, None, None, None)
lm.load_asr_model()
t9 = time.perf_counter()
asr_loaded = lm._model_loaded.get("sensevoice", False)
print(f"    Load: {(t9-t8)*1000:.0f}ms, loaded={asr_loaded}")

if asr_loaded:
    dummy_np = np.random.randn(16000).astype(np.float32) * 0.01
    t10 = time.perf_counter()
    lm._transcribe(None, waveform=dummy_np)
    t11 = time.perf_counter()
    print(f"    First inference: {(t11-t10)*1000:.0f}ms")

if active_vp and asr_loaded:
    print("\n=== Offline model loading passed ===")
else:
    print("\n=== Offline model loading has failures ===")
