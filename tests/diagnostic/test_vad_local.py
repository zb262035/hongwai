import os
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
from _bootstrap import ensure_project_root
ensure_project_root()
import time
import numpy as np

print("Testing local Silero VAD loading...\n")

t0 = time.perf_counter()
from app.vad import is_speech
t1 = time.perf_counter()
print(f"Import app.vad: {(t1-t0)*1000:.0f}ms")

dummy = np.random.randn(16000).astype(np.float32) * 0.01

t2 = time.perf_counter()
result = is_speech(dummy, sample_rate=16000)
t3 = time.perf_counter()
print(f"First is_speech (triggers model load): {(t3-t2)*1000:.0f}ms, result: {result}")

t4 = time.perf_counter()
result2 = is_speech(dummy, sample_rate=16000)
t5 = time.perf_counter()
print(f"Second is_speech: {(t5-t4)*1000:.0f}ms, result: {result2}")

print("\nDone - model loaded from local project directory")
