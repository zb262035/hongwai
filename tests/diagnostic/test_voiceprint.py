#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Test voiceprint model loading"""
import os
import sys
from _bootstrap import ensure_project_root
ensure_project_root()

# Set offline mode
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

print("=== Testing Voiceprint Model Loading ===\n")

try:
    from app.managers.voiceprint_manager import VoiceprintManager

    print("Creating VoiceprintManager...")
    manager = VoiceprintManager(user_manager=None)

    print(f"Device: {manager.device}")
    print(f"Current model: {manager.current_model}")

    print("\nLoading CAM++ model...")
    manager.load_model()

    if manager.campplus_model is not None:
        print("[OK] CAM++ model loaded successfully!")
        print(f"  Model type: {type(manager.campplus_model)}")
        print(f"  Device: {manager.device}")
    elif manager.wespeaker_model is not None:
        print("[OK] WeSpeaker model loaded successfully!")
    else:
        print("[ERROR] No model loaded!")

except Exception as e:
    print(f"[ERROR] {e}")
    import traceback
    traceback.print_exc()
