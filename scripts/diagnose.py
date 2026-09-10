#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
完整诊断脚本 - 模拟服务器启动流程
用于诊断模型加载问题
"""
import os
import sys
from pathlib import Path

# Allow both `python scripts/diagnose.py` and `python -m scripts.diagnose`.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

# 设置离线模式
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

print("=" * 60)
print("服务器启动诊断工具")
print("=" * 60)
print()

# 步骤 1：检查工作目录
print("[1/6] 检查工作目录...")
cwd = os.getcwd()
print(f"  当前目录: {cwd}")
if not os.path.exists("app/main.py"):
    print("  [ERROR] 工作目录不正确！应该在项目根目录运行")
    sys.exit(1)
print("  [OK] 工作目录正确")
print()

# 步骤 2：检查依赖
print("[2/6] 检查关键依赖...")
try:
    import torch
    print(f"  [OK] PyTorch {torch.__version__}")
    if torch.cuda.is_available():
        print(f"  [OK] CUDA: {torch.cuda.get_device_name(0)}")
    else:
        print("  [WARNING] CUDA 不可用")
except Exception as e:
    print(f"  [ERROR] PyTorch: {e}")

try:
    from speakerlab.models.campplus.DTDNN import CAMPPlus  # noqa: F401
    print("  [OK] CAM++ (speakerlab)")
except Exception as e:
    print(f"  [WARNING] CAM++ 不可用: {e}")
    print("            将尝试使用 WeSpeaker 作为声纹备选引擎")

try:
    import wespeakerruntime  # noqa: F401
    print("  [OK] WeSpeaker")
except Exception as e:
    print(f"  [ERROR] WeSpeaker: {e}")

try:
    import onnxruntime
    providers = onnxruntime.get_available_providers()
    gpu_provider = "CPU"
    if "CUDAExecutionProvider" in providers:
        gpu_provider = "CUDA"
    elif "DmlExecutionProvider" in providers:
        gpu_provider = "DirectML"
    print(f"  [OK] ONNX Runtime {onnxruntime.__version__} ({gpu_provider})")
except Exception as e:
    print(f"  [ERROR] ONNX Runtime: {e}")

try:
    import sounddevice  # noqa: F401
    print("  [OK] sounddevice (服务端麦克风监听)")
except Exception as e:
    print(f"  [WARNING] sounddevice 不可用: {e}")
    print("            浏览器录音可继续使用，服务端麦克风监听不可用")
print()

# 步骤 3：检查模型文件
print("[3/6] 检查模型文件...")
from app.config import SENSEVOICE_FILES, SENSEVOICE_MODEL_DIR

models_to_check = [
    "models/campplus/campplus_cn_common.bin",
    "models/wespeaker/voxceleb_resnet34/voxceleb_resnet34_LM.onnx",
]
models_to_check.extend(os.path.join(SENSEVOICE_MODEL_DIR, f) for f in SENSEVOICE_FILES)

missing_models = []
for model_path in models_to_check:
    if os.path.exists(model_path):
        size = os.path.getsize(model_path) / 1024 / 1024
        print(f"  [OK] {model_path} ({size:.1f} MB)")
    else:
        missing_models.append(model_path)
        print(f"  [MISSING] {model_path}")
print()

# 步骤 4：测试声纹管理器
print("[4/6] 测试 VoiceprintManager...")
vp_manager = None
try:
    from app.managers.voiceprint_manager import VoiceprintManager
    vp_manager = VoiceprintManager(user_manager=None)
    print(f"  创建成功，device: {vp_manager.device}")

    print("  加载模型...")
    vp_manager.load_model()

    if vp_manager.campplus_model is not None:
        print("  [OK] CAM++ 模型已加载")
        print(f"       类型: {type(vp_manager.campplus_model)}")
        print(f"       设备: {vp_manager.device}")
    elif vp_manager.wespeaker_model is not None:
        print("  [OK] WeSpeaker 模型已加载（CAM++ 不可用时的备选）")
    else:
        print("  [ERROR] 声纹模型加载失败")
except Exception as e:
    print(f"  [ERROR] {e}")
    import traceback
    traceback.print_exc()
print()

# 步骤 5：测试监听管理器
print("[5/6] 测试 ListenManager...")
listen_manager = None
try:
    from app.managers.listen_manager import ListenManager
    from app.managers.user_manager import UserManager

    user_mgr = UserManager()
    listen_manager = ListenManager(user_mgr, vp_manager, None, None, None)
    print("  创建成功")

    print("  加载 ASR 模型...")
    listen_manager.load_asr_model()

    if listen_manager._model_loaded.get("sensevoice"):
        print("  [OK] SenseVoice 已加载")
    elif listen_manager._model_loaded.get("vosk"):
        print("  [OK] Vosk 已加载")
    else:
        print("  [WARNING] ASR 模型未加载（可能需要首次使用时延迟加载）")

    print(f"  GPU 状态: {listen_manager._gpu_available}")
except Exception as e:
    print(f"  [ERROR] {e}")
    import traceback
    traceback.print_exc()
print()

# 步骤 6：总结
print("[6/6] 诊断总结")
print("-" * 60)
voiceprint_ok = vp_manager is not None and (
    vp_manager.campplus_model is not None or vp_manager.wespeaker_model is not None
)
asr_ok = listen_manager is not None and any(listen_manager._model_loaded.values())

if missing_models:
    print("[WARNING] 存在缺失模型文件：")
    for model_path in missing_models:
        print(f"  - {model_path}")

if voiceprint_ok:
    active_engine = "CAM++" if vp_manager.campplus_model is not None else "WeSpeaker"
    print(f"[SUCCESS] 声纹模型加载成功，当前引擎: {active_engine}")
else:
    print("[FAILED] 声纹模型加载失败")

if asr_ok:
    active_asr = next(k for k, v in listen_manager._model_loaded.items() if v)
    print(f"[SUCCESS] ASR 模型加载成功，当前引擎: {active_asr}")
else:
    print("[FAILED] ASR 模型加载失败")

if voiceprint_ok and asr_ok and not missing_models:
    print()
    print("系统核心模型诊断通过。")
else:
    print()
    print("建议：")
    print("- 确认在 conda 的 hongwai 环境中运行")
    print("- 运行 pip install -r requirements.txt 补齐依赖")
    print("- 根据部署文档重新下载缺失模型文件")
    print("- 运行 nvidia-smi 检查 GPU 状态")

print()
print("=" * 60)
print("诊断完成")
print("=" * 60)
