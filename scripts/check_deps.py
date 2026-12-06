#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Project runtime dependency health check.

This script is the supported dependency check for this project. It treats
known `onnxruntime` package-name metadata warnings as non-fatal when the GPU
runtime is actually importable and exposes CUDAExecutionProvider.
"""
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

KNOWN_PIP_CHECK_NOISE = (
    "requires onnxruntime, which is not installed",
    "has requirement onnxruntime==",
)

failures = []
warnings = []


def ok(message):
    print(f"[OK] {message}")


def warn(message):
    warnings.append(message)
    print(f"[WARNING] {message}")


def fail(message):
    failures.append(message)
    print(f"[ERROR] {message}")


print("=== Runtime Dependency Health Check ===\n")

# Python
print(f"Python: {sys.version.split()[0]}")
if sys.version_info < (3, 10):
    fail("Python 3.10+ is required")

print("\n=== Core Imports ===")
try:
    import fastapi  # noqa: F401
    import uvicorn  # noqa: F401
    import serial  # noqa: F401
    import numpy  # noqa: F401
    import scipy  # noqa: F401
    import soundfile  # noqa: F401
    ok("Core web/audio/serial packages import")
except Exception as e:
    fail(f"Core package import failed: {e}")

try:
    import sounddevice  # noqa: F401
    ok("sounddevice imports (server-side microphone)")
except Exception as e:
    warn(f"sounddevice unavailable; browser recording still works: {e}")

try:
    import pyautogui  # noqa: F401
    ok("pyautogui imports (PPT keyboard fallback)")
except Exception as e:
    warn(f"pyautogui unavailable; COM PPT control may still work: {e}")

print("\n=== PyTorch / Speaker Models ===")
try:
    import torch
    ok(f"PyTorch {torch.__version__}")
    cuda_ok = torch.cuda.is_available()
    print(f"  CUDA available: {cuda_ok}")
    if cuda_ok:
        print(f"  CUDA device: {torch.cuda.get_device_name(0)}")
    else:
        warn("PyTorch CUDA unavailable; voiceprint may run on CPU")
except Exception as e:
    fail(f"PyTorch import failed: {e}")

try:
    from speakerlab.models.campplus.DTDNN import CAMPPlus  # noqa: F401
    ok("CAM++ speakerlab imports")
except Exception as e:
    warn(f"CAM++ speakerlab unavailable; WeSpeaker fallback may be used: {e}")

try:
    import wespeakerruntime  # noqa: F401
    ok("WeSpeaker imports")
except Exception as e:
    fail(f"WeSpeaker import failed: {e}")

print("\n=== ONNX Runtime ===")
try:
    import onnxruntime as ort
    providers = ort.get_available_providers()
    ok(f"ONNX Runtime {ort.__version__}")
    print(f"  Providers: {providers}")
    if "CUDAExecutionProvider" in providers:
        ok("CUDAExecutionProvider available")
    else:
        fail("CUDAExecutionProvider missing; do not install CPU onnxruntime over onnxruntime-gpu")
except Exception as e:
    fail(f"ONNX Runtime import failed: {e}")

print("\n=== ASR / Voiceprint Runtime Imports ===")
try:
    from sensevoice.onnx.sense_voice_ort_session import SenseVoiceInferenceSession  # noqa: F401
    from sensevoice.utils.frontend import WavFrontend  # noqa: F401
    ok("SenseVoice ONNX imports")
except Exception as e:
    fail(f"SenseVoice ONNX import failed: {e}")

try:
    from vosk import Model as VoskModel  # noqa: F401
    ok("Vosk imports")
except Exception as e:
    warn(f"Vosk unavailable; SenseVoice can still be primary ASR: {e}")

print("\n=== Model Files ===")
from app.config import (
    CAMPPLUS_MODEL_DIR,
    SENSEVOICE_FILES,
    SENSEVOICE_MODEL_DIR,
    VOSK_MODEL_DIR,
    WESPEAKER_MODEL_DIR,
)

model_paths = [
    Path(CAMPPLUS_MODEL_DIR) / "campplus_cn_common.bin",
    Path(WESPEAKER_MODEL_DIR) / "voxceleb_resnet34_LM.onnx",
]
model_paths.extend(Path(SENSEVOICE_MODEL_DIR) / name for name in SENSEVOICE_FILES)

for path in model_paths:
    if path.exists():
        print(f"[OK] {path} ({path.stat().st_size / 1024 / 1024:.2f} MB)")
    else:
        fail(f"Missing model file: {path}")

if Path(VOSK_MODEL_DIR).exists():
    ok(f"Vosk model directory exists: {VOSK_MODEL_DIR}")
else:
    warn(f"Vosk fallback model directory missing: {VOSK_MODEL_DIR}")

print("\n=== pip check ===")
try:
    result = subprocess.run(
        [sys.executable, "-m", "pip", "check"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        ok("pip check clean")
    else:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        unexpected = []
        ignored = []
        for line in lines:
            if any(marker in line for marker in KNOWN_PIP_CHECK_NOISE):
                ignored.append(line)
            else:
                unexpected.append(line)
        if ignored:
            warn("Ignored known onnxruntime metadata warnings:")
            for line in ignored:
                print(f"  - {line}")
        if unexpected:
            fail("Unexpected pip check issues:")
            for line in unexpected:
                print(f"  - {line}")
        elif ignored:
            ok("No unexpected pip check issues")
except Exception as e:
    warn(f"Could not run pip check: {e}")

print("\n=== Summary ===")
if warnings:
    print(f"Warnings: {len(warnings)}")
if failures:
    print(f"Failures: {len(failures)}")
    for item in failures:
        print(f"  - {item}")
    sys.exit(1)

print("Runtime dependency health check passed.")
