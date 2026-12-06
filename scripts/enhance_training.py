# -*- coding: utf-8 -*-
"""离线增强脚本：使用已保存的录音素材重新训练声纹模型。

用法（从项目根目录运行）：
    conda activate hongwai
    python scripts/enhance_training.py <用户名>                  # 使用该用户最新素材
    python scripts/enhance_training.py <用户名> --all            # 使用该用户的所有素材
    python scripts/enhance_training.py <用户名> --samples data/train_samples/xxx_yyy [--samples ...]
    python scripts/enhance_training.py --list                    # 列出所有可用素材

说明：
    v2 起脚本不再自行计算嵌入/合并/保存——那套逻辑与在线管线脱节过
    （强制 CAM++、单向量、旧文件名）。现在脚本把素材交给
    VoiceprintManager.update_voiceprint / register_voiceprint，与页面上的
    二次增强/长录音导入走完全相同的生产管线（EMA 合并、短/长域分桶、
    混淆拒绝门、元数据、留档）。用户无声纹时自动走注册。
"""
import argparse
import base64
import glob
import io
import json
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_PROJECT_ROOT)
sys.path.insert(0, _PROJECT_ROOT)

os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

TRAIN_SAMPLES_DIR = 'data/train_samples'


def list_available_samples():
    """List all available training sample folders."""
    if not os.path.isdir(TRAIN_SAMPLES_DIR):
        print("No train_samples directory found.")
        return
    folders = sorted(glob.glob(os.path.join(TRAIN_SAMPLES_DIR, '*_*')))
    if not folders:
        print("No training samples found.")
        return
    print(f"{'Folder':<46} {'User':<10} {'Method':<11} {'Samples'}")
    print("-" * 80)
    for folder in folders:
        meta_path = os.path.join(folder, 'meta.json')
        if os.path.exists(meta_path):
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            print(f"{os.path.basename(folder):<46} {meta.get('username', '?'):<10} "
                  f"{meta.get('method', '?'):<11} {meta.get('sample_count', '?')}")
        else:
            print(f"{os.path.basename(folder):<46} (no meta.json)")


def find_all_samples(username):
    """Find ALL training sample folders for a user."""
    return sorted(glob.glob(os.path.join(TRAIN_SAMPLES_DIR, f'{username}_*')))


def wavs_to_base64(sample_dirs, max_s=15.0):
    """读取素材目录的 WAV → 16k 单声道 float32 → 16-bit WAV 字节 → base64。
    超长单条截断到 max_s (与稿件切分段长同量级)。"""
    import numpy as np
    import soundfile as sf
    b64_list = []
    for d in sample_dirs:
        print(f"\nLoading samples from {d}/")
        for wf in sorted(glob.glob(os.path.join(d, 'sample_*.wav'))):
            try:
                data, sr = sf.read(wf)
                if len(data.shape) > 1:
                    data = data.mean(axis=1)
                if sr != 16000:
                    from scipy import signal
                    data = signal.resample(data, int(len(data) * 16000 / sr))
                data = data.astype(np.float32)
                max_n = int(max_s * 16000)
                if len(data) > max_n:
                    data = data[:max_n]
                from scipy.io import wavfile
                buf = io.BytesIO()
                wavfile.write(buf, 16000, (np.clip(data, -1.0, 1.0) * 32767).astype(np.int16))
                b64_list.append(base64.b64encode(buf.getvalue()).decode('ascii'))
                print(f"  {os.path.basename(wf)}: {len(data)/16000:.1f}s ✓")
            except Exception as e:
                print(f"  Failed to load {wf}: {e}")
    return b64_list


def enhance_training(username, sample_dirs):
    """把素材交给与页面一致的生产管线 (无声纹时自动走注册)。"""
    from app.managers.voiceprint_manager import VoiceprintManager
    vp = VoiceprintManager()
    vp.load_model()
    if not vp.loaded:
        print("ERROR: Failed to load voiceprint model.")
        return False

    b64_list = wavs_to_base64(sample_dirs)
    if not b64_list:
        print("ERROR: No audio samples loaded.")
        return False
    print(f"\nTotal samples: {len(b64_list)}")

    has_vp = os.path.exists(vp._vp_path(username))
    if has_vp:
        print("Existing voiceprint found → update (二次增强管线)")
        ok, msg, meta = vp.update_voiceprint(username, b64_list)
    else:
        print("No voiceprint for current model → register (注册管线)")
        ok, msg, meta = vp.register_voiceprint(username, b64_list)
    if ok:
        print(f"\nDone: {msg}")
        if meta:
            print(f"  quality={meta.get('quality_score')} 分, version={meta.get('version')}, "
                  f"model={meta.get('voiceprint_model', vp._active_family)}")
        return True
    print(f"\nFAILED: {msg}")
    return False


def main():
    parser = argparse.ArgumentParser(description='声纹增强训练脚本 (生产管线版)')
    parser.add_argument('username', nargs='?', help='用户名')
    parser.add_argument('--samples', help='指定素材目录路径（可多次使用）', action='append')
    parser.add_argument('--list', action='store_true', help='列出所有可用素材')
    parser.add_argument('--all', action='store_true', help='使用该用户的所有素材进行训练')
    args = parser.parse_args()

    if args.list:
        list_available_samples()
        return

    if not args.username:
        parser.print_help()
        print("\n示例:")
        print("  python scripts/enhance_training.py 模型                    # 使用最新素材")
        print("  python scripts/enhance_training.py 模型 --all              # 使用所有素材")
        print("  python scripts/enhance_training.py 模型 --samples data/train_samples/模型_20260912_175039")
        return

    from app.managers.user_manager import is_safe_username
    if not is_safe_username(args.username):
        print(f"ERROR: Invalid username '{args.username}'")
        return

    if args.samples:
        sample_dirs = args.samples
        for d in sample_dirs:
            if not os.path.isdir(d):
                print(f"ERROR: Directory not found: {d}")
                return
    elif args.all:
        sample_dirs = find_all_samples(args.username)
        if not sample_dirs:
            print(f"No training samples found for user '{args.username}'")
            return
    else:
        all_dirs = find_all_samples(args.username)
        if not all_dirs:
            print(f"No training samples found for user '{args.username}'")
            print("Use --list to see available samples.")
            return
        sample_dirs = [all_dirs[-1]]

    print(f"User: {args.username}")
    print(f"Sample directories: {len(sample_dirs)}")
    for d in sample_dirs:
        print(f"  - {d}")

    if enhance_training(args.username, sample_dirs):
        print("\nDone! Voiceprint trained successfully.")
    else:
        sys.exit(1)


if __name__ == '__main__':
    main()
