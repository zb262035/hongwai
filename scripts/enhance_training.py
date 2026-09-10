"""
增强训练脚本：使用已保存的录音素材重新训练声纹模型。

用法（从项目根目录运行）：
    conda run -n zstar python scripts/enhance_training.py <用户名>
    conda run -n zstar python scripts/enhance_training.py <用户名> --samples data/train_samples/zhangxin_20260527_093000
    conda run -n zstar python scripts/enhance_training.py --list   # 列出所有可用素材

流程：
    1. 读取指定用户在 data/train_samples/ 下的 WAV 文件
    2. 加载 CAM++ 声纹模型
    3. 对每段音频提取嵌入 + 数据增强
    4. 加权平均得到最终声纹，保存到 data/voiceprints/<username>.pt
"""
import argparse
import json
import os
import sys
import glob

# Project root is parent of scripts/
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_PROJECT_ROOT)
sys.path.insert(0, _PROJECT_ROOT)

os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

TRAIN_SAMPLES_DIR = 'data/train_samples'
VOICEPRINTS_DIR = 'data/voiceprints'


def list_available_samples():
    """List all available training sample folders."""
    if not os.path.isdir(TRAIN_SAMPLES_DIR):
        print("No train_samples directory found.")
        return
    folders = sorted(glob.glob(os.path.join(TRAIN_SAMPLES_DIR, '*_*')))
    if not folders:
        print("No training samples found.")
        return
    print(f"{'Folder':<45} {'User':<15} {'Method':<10} {'Samples'}")
    print("-" * 80)
    for folder in folders:
        meta_path = os.path.join(folder, 'meta.json')
        if os.path.exists(meta_path):
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            print(f"{folder:<45} {meta.get('username', '?'):<15} "
                  f"{meta.get('method', '?'):<10} {meta.get('sample_count', '?')}")
        else:
            print(f"{folder:<45} (no meta.json)")


def find_latest_samples(username):
    """Find the latest training sample folder for a user."""
    pattern = os.path.join(TRAIN_SAMPLES_DIR, f'{username}_*')
    folders = sorted(glob.glob(pattern))
    if not folders:
        return None
    return folders[-1]


def find_all_samples(username):
    """Find ALL training sample folders for a user."""
    pattern = os.path.join(TRAIN_SAMPLES_DIR, f'{username}_*')
    return sorted(glob.glob(pattern))


def load_wav_files(sample_dir):
    import numpy as np
    """Load all WAV files from a directory, return list of numpy arrays."""
    import soundfile as sf
    wav_files = sorted(glob.glob(os.path.join(sample_dir, 'sample_*.wav')))
    if not wav_files:
        print(f"  No WAV files found in {sample_dir}")
        return []
    samples = []
    for wf in wav_files:
        try:
            data, sr = sf.read(wf)
            if len(data.shape) > 1:
                data = data.mean(axis=1)
            if sr != 16000:
                from scipy import signal
                data = signal.resample(data, int(len(data) * 16000 / sr))
            samples.append(data.astype(np.float32))
            duration = len(data) / sr
            print(f"  Loaded {os.path.basename(wf)}: {duration:.1f}s, {sr}Hz")
        except Exception as e:
            print(f"  Failed to load {wf}: {e}")
    return samples


def enhance_training(username, sample_dirs, output_path=None):
    """Run enhanced training using saved audio samples."""
    import torch
    import torchaudio

    # Collect all audio from all sample directories
    all_audio = []
    for d in sample_dirs:
        print(f"\nLoading samples from {d}/")
        samples = load_wav_files(d)
        all_audio.extend(samples)

    if not all_audio:
        print("ERROR: No audio samples loaded.")
        return False

    print(f"\nTotal audio samples: {len(all_audio)}")

    # Load voiceprint model
    print("\nLoading voiceprint model...")
    from app.managers.voiceprint_manager import VoiceprintManager, _init_imports
    _init_imports()

    vp = VoiceprintManager()
    vp.load_model()

    if not vp.campplus_model and not vp.wespeaker_model:
        print("ERROR: Failed to load voiceprint model.")
        return False

    print(f"Model loaded: {'CAM++' if vp.campplus_model else 'WeSpeaker'} on {vp.device}")

    # Load existing voiceprint if present
    if output_path is None:
        output_path = os.path.join(VOICEPRINTS_DIR, f'{username}.pt')

    existing_emb = None
    existing_samples = 0
    if os.path.exists(output_path):
        existing_emb = torch.load(output_path, weights_only=True, map_location=vp.device)
        if existing_emb.dim() > 1:
            existing_emb = existing_emb.squeeze()
        # Read existing metadata for sample count
        try:
            from app import storage
            storage.init_db()
            details = storage.get_user_details(username)
            if details and details.get('voiceprints'):
                existing_samples = details['voiceprints'].get('training_samples', 3)
        except Exception:
            existing_samples = 3
        print(f"Existing voiceprint loaded ({existing_samples} previous samples)")

    # Extract embeddings from all audio samples
    print("\nExtracting embeddings...")
    all_embs = []
    is_original_flags = []

    for idx, audio_np in enumerate(all_audio):
        waveform = torch.from_numpy(audio_np).float().unsqueeze(0)
        # Normalize
        max_val = torch.max(torch.abs(waveform))
        if max_val > 0:
            waveform = waveform / max_val * 0.95

        # Original embedding
        emb = vp._get_embedding_from_waveform(waveform)
        if emb is not None:
            all_embs.append(emb)
            is_original_flags.append(True)
            print(f"  Sample {idx+1}: embedding extracted")

        # Augmented versions
        aug_waveforms, orig_flags = vp._augment_audio(waveform)
        for i, aw in enumerate(aug_waveforms):
            a_emb = vp._get_embedding_from_waveform(aw)
            if a_emb is not None:
                all_embs.append(a_emb)
                is_original_flags.append(orig_flags[i])
    print(f"Total embeddings (with augmentation): {len(all_embs)}")

    if not all_embs:
        print("ERROR: No valid embeddings extracted.")
        return False

    # Outlier detection
    valid_idx, outlier_idx = vp._detect_outliers(all_embs)
    print(f"Valid: {len(valid_idx)}, Outliers removed: {len(outlier_idx)}")

    # Weighted average
    new_emb = vp._weighted_average(all_embs, valid_idx, is_original_flags)

    # Merge with existing voiceprint
    if existing_emb is not None:
        if existing_emb.device != new_emb.device:
            existing_emb = existing_emb.to(new_emb.device)
        if existing_emb.shape[0] != new_emb.shape[0]:
            print(f"WARNING: Dimension mismatch (existing={existing_emb.shape[0]}, "
                  f"new={new_emb.shape[0]}). Using new embedding only.")
        else:
            total = existing_samples + len(all_audio)
            merged = (existing_emb * existing_samples + new_emb * len(all_audio)) / total
            new_emb = merged
            print(f"Merged with existing voiceprint (weighted: {existing_samples} old + "
                  f"{len(all_audio)} new = {total} total)")

    # Quality check
    quality = vp._check_quality(all_embs)
    print(f"\nQuality score: {quality['score']}/100")
    print(f"  Consistency: {quality['consistency']}")
    print(f"  Avg similarity: {quality.get('avg_similarity', 'N/A')}")

    # Save
    os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
    torch.save(new_emb, output_path)
    print(f"\nVoiceprint saved to {output_path}")

    # Update metadata in database
    try:
        from app import storage
        storage.init_db()
        from datetime import datetime, timezone
        old_meta = None
        try:
            details = storage.get_user_details(username)
            if details:
                old_meta = details.get('voiceprints')
        except Exception:
            pass

        total_samples = (existing_samples + len(all_audio)) if existing_emb is not None else len(all_audio)
        old_version = old_meta.get('version', '1.0') if old_meta else '1.0'
        parts = old_version.replace('-pro', '').split('.')
        try:
            new_ver = f"{parts[0]}.{int(parts[1]) + 1}-pro"
        except (ValueError, IndexError):
            new_ver = old_version + ".1"

        metadata = {
            "file_path": output_path,
            "registered_at": old_meta.get('registered_at') if old_meta else datetime.now(timezone.utc).isoformat(),
            "quality_score": quality['score'],
            "version": new_ver,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "training_samples": total_samples,
            "augmented_samples": len(all_embs),
            "status": "active",
            "training_method": "offline-enhance"
        }
        storage.update_voiceprint_meta(username, metadata)
        print(f"Metadata updated in database (v{new_ver})")
    except Exception as e:
        print(f"Warning: Could not update database metadata: {e}")

    return True


def main():
    parser = argparse.ArgumentParser(description='声纹增强训练脚本')
    parser.add_argument('username', nargs='?', help='用户名')
    parser.add_argument('--samples', help='指定素材目录路径（可多次使用）', action='append')
    parser.add_argument('--list', action='store_true', help='列出所有可用素材')
    parser.add_argument('--all', action='store_true', help='使用该用户的所有素材进行训练')
    parser.add_argument('--output', help='输出声纹文件路径')
    args = parser.parse_args()

    if args.list:
        list_available_samples()
        return

    if not args.username:
        parser.print_help()
        print("\n示例:")
        print("  python enhance_training.py zhangxin                    # 使用最新素材")
        print("  python enhance_training.py zhangxin --all              # 使用所有素材")
        print("  python enhance_training.py zhangxin --samples train_samples/zhangxin_20260527_093000")
        return

    username = args.username

    # Validate username
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        print(f"ERROR: Invalid username '{username}'")
        return

    if args.samples:
        # Use specified directories
        sample_dirs = args.samples
        for d in sample_dirs:
            if not os.path.isdir(d):
                print(f"ERROR: Directory not found: {d}")
                return
    elif args.all:
        # Use all sample directories for this user
        sample_dirs = find_all_samples(username)
        if not sample_dirs:
            print(f"No training samples found for user '{username}'")
            return
    else:
        # Use latest samples
        latest = find_latest_samples(username)
        if not latest:
            print(f"No training samples found for user '{username}'")
            print("Use --list to see available samples.")
            return
        sample_dirs = [latest]

    print(f"User: {username}")
    print(f"Sample directories: {len(sample_dirs)}")
    for d in sample_dirs:
        print(f"  - {d}")

    success = enhance_training(username, sample_dirs, args.output)
    if success:
        print("\nDone! Voiceprint enhanced successfully.")
    else:
        print("\nFailed.")
        sys.exit(1)


if __name__ == '__main__':
    main()
