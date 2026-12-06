#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Measure model loading and inference timing through project managers."""
import os
import time

from _bootstrap import ensure_project_root
ensure_project_root()

os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

print("=== Timing Test ===\n")

import numpy as np
import torch

# 1. ASR through ListenManager
print("[1] ASR model")
t0 = time.perf_counter()
from app.managers.listen_manager import ListenManager
t1 = time.perf_counter()
print(f"    Import ListenManager: {(t1-t0)*1000:.0f}ms")

lm = ListenManager(None, None, None, None, None)
t2 = time.perf_counter()
lm.load_asr_model()
t3 = time.perf_counter()
asr_loaded = next((k for k, v in lm._model_loaded.items() if v), None)
print(f"    Load: {(t3-t2)*1000:.0f}ms, active={asr_loaded}")

if asr_loaded:
    dummy_np = np.random.randn(16000).astype(np.float32) * 0.01
    t4 = time.perf_counter()
    lm._transcribe(None, waveform=dummy_np)
    t5 = time.perf_counter()
    print(f"    First inference: {(t5-t4)*1000:.0f}ms")

    t6 = time.perf_counter()
    lm._transcribe(None, waveform=dummy_np)
    t7 = time.perf_counter()
    print(f"    Second inference: {(t7-t6)*1000:.0f}ms")

# 2. Voiceprint through VoiceprintManager
print("\n[2] Voiceprint model")
t8 = time.perf_counter()
from app.managers.voiceprint_manager import VoiceprintManager
t9 = time.perf_counter()
print(f"    Import VoiceprintManager: {(t9-t8)*1000:.0f}ms")

vp = VoiceprintManager(user_manager=None)
t10 = time.perf_counter()
vp.load_model()
t11 = time.perf_counter()
active_vp = "campplus" if vp.campplus_model is not None else "wespeaker" if vp.wespeaker_model is not None else None
print(f"    Load: {(t11-t10)*1000:.0f}ms, active={active_vp}, device={vp.device}")

if active_vp:
    waveform = torch.randn(1, 16000)
    t12 = time.perf_counter()
    vp._get_embedding_from_waveform(waveform)
    t13 = time.perf_counter()
    print(f"    First inference: {(t13-t12)*1000:.0f}ms")

    t14 = time.perf_counter()
    vp._get_embedding_from_waveform(waveform)
    t15 = time.perf_counter()
    print(f"    Second inference: {(t15-t14)*1000:.0f}ms")

# 3. Silero VAD through local wrapper
print("\n[3] Silero VAD")
t16 = time.perf_counter()
from app.vad import is_speech
t17 = time.perf_counter()
print(f"    Import app.vad: {(t17-t16)*1000:.0f}ms")

vad_dummy = np.random.randn(16000).astype(np.float32) * 0.01
t18 = time.perf_counter()
is_speech(vad_dummy, sample_rate=16000)
t19 = time.perf_counter()
print(f"    First inference: {(t19-t18)*1000:.0f}ms")

t20 = time.perf_counter()
is_speech(vad_dummy, sample_rate=16000)
t21 = time.perf_counter()
print(f"    Second inference: {(t21-t20)*1000:.0f}ms")

# 4. Voiceprint cache loading
print("\n[4] Voiceprint cache")
users = []
try:
    from app import storage
    storage.init_db()
    users = storage.get_users()
except Exception as e:
    print(f"    Could not read users: {e}")

if users:
    t22 = time.perf_counter()
    loaded = sum(1 for user in users if vp._get_cached_embedding(user) is not None)
    t23 = time.perf_counter()
    print(f"    Load {loaded}/{len(users)} voiceprint embeddings: {(t23-t22)*1000:.0f}ms")
else:
    print("    No users found")

print("\n=== Summary ===")
print(f"ASR active: {asr_loaded or 'none'}")
print(f"Voiceprint active: {active_vp or 'none'}")
print(f"VAD: local wrapper")
