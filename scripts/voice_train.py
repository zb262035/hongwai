"""
离线声纹训练脚本 — 提供录音文件即可训练，效果与网页端一致。

用法（从项目根目录运行）：
    conda run -n zstar python scripts/voice_train.py <用户名> <音频文件1> [音频文件2] ...
    conda run -n zstar python scripts/voice_train.py zhangxin recording1.wav recording2.wav recording3.wav
    conda run -n zstar python scripts/voice_train.py zhangxin voice/*.wav

流程（与网页端完全相同）：
    1. 读取音频文件，重采样到 16kHz 单声道
    2. CAM++ 提取声纹嵌入
    3. 数据增强（噪声/速度/音量/混响/频带限制）→ 最多 57 个嵌入
    4. 离群点检测 → 加权平均 → 最终声纹
    5. 保存到 voiceprints/<用户名>.pt + 更新数据库
    6. 训练素材备份到 train_samples/

支持的音频格式：WAV、MP3、FLAC、OGG、M4A 等所有 soundfile/torchaudio 支持的格式。
建议提供 3 段以上、每段 5-10 秒的清晰语音。
"""
import argparse
import base64
import json
import os
import sys
import time

os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'


def load_audio_file(filepath):
    """Load audio file → 16kHz mono float32 numpy array."""
    import numpy as np

    # Try torchaudio first (supports more formats)
    try:
        import torch, torchaudio
        waveform, sr = torchaudio.load(filepath)
        if waveform.shape[0] > 1:
            waveform = waveform.mean(dim=0, keepdim=True)
        if sr != 16000:
            waveform = torchaudio.transforms.Resample(sr, 16000)(waveform)
        audio_np = waveform.squeeze().numpy().astype(np.float32)
        return audio_np, 16000
    except Exception:
        pass

    # Fallback to soundfile
    try:
        import soundfile as sf
        data, sr = sf.read(filepath, dtype='float32')
        if len(data.shape) > 1:
            data = data.mean(axis=1)
        if sr != 16000:
            from scipy import signal
            gcd = np.gcd(16000, sr)
            data = signal.resample_poly(data, 16000 // gcd, sr // gcd)
        return data.astype(np.float32), 16000
    except Exception:
        pass

    # Last resort: scipy wavfile
    try:
        from scipy.io import wavfile
        import numpy as np
        sr, data = wavfile.read(filepath)
        if data.dtype == np.int16:
            data = data.astype(np.float32) / 32768.0
        elif data.dtype == np.int32:
            data = data.astype(np.float32) / 2147483648.0
        elif data.dtype != np.float32:
            data = data.astype(np.float32)
        if len(data.shape) > 1:
            data = data.mean(axis=1)
        if sr != 16000:
            from scipy import signal
            gcd = np.gcd(16000, sr)
            data = signal.resample_poly(data, 16000 // gcd, sr // gcd)
        return data.astype(np.float32), 16000
    except Exception as e:
        print(f"  ERROR: Cannot load {filepath}: {e}")
        return None, 0


def audio_to_base64_wav(audio_np, sr=16000):
    """Convert numpy audio array to base64-encoded WAV bytes."""
    import io, wave, numpy as np
    buf = io.BytesIO()
    int_data = (np.clip(audio_np, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(int_data.tobytes())
    return base64.b64encode(buf.getvalue()).decode()


def train(username, audio_files, enhance=False):
    """Train voiceprint from audio files (same pipeline as web)."""
    # Project root is parent of scripts/
    _project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.chdir(_project_root)
    sys.path.insert(0, _project_root)

    # Load audio files
    print(f"\n{'='*60}")
    print(f"  声纹{'增强' if enhance else '训练'}")
    print(f"  用户: {username}")
    print(f"  音频文件: {len(audio_files)} 个")
    print(f"{'='*60}\n")

    samples_b64 = []
    for i, fpath in enumerate(audio_files):
        print(f"  [{i+1}/{len(audio_files)}] {os.path.basename(fpath)}")
        audio, sr = load_audio_file(fpath)
        if audio is None:
            print(f"      SKIP: 无法加载")
            continue
        duration = len(audio) / sr
        peak = max(abs(audio.max()), abs(audio.min()))
        print(f"      {duration:.1f}s | {sr}Hz | peak={peak:.3f}")
        if duration < 1.0:
            print(f"      WARNING: 时长不足1秒，建议使用5-10秒音频")
        if peak < 0.01:
            print(f"      WARNING: 音量极低，可能是静音或空白")
        samples_b64.append(audio_to_base64_wav(audio, sr))

    if not samples_b64:
        print("\nERROR: 没有可用的音频文件")
        return False

    print(f"\n  有效音频: {len(samples_b64)} 段")

    # Init managers
    from app import storage
    storage.init_db()

    from app.managers.user_manager import UserManager
    from app.managers.voiceprint_manager import VoiceprintManager

    um = UserManager()

    # Ensure user exists
    if not um.get_user_details(username):
        storage.add_user(username)
        print(f"  已创建用户: {username}")

    vp = VoiceprintManager(um)
    vp.load_model()

    if not vp.campplus_model and not vp.wespeaker_model:
        print("\nERROR: 声纹模型加载失败")
        return False

    model_name = "CAM++" if vp.campplus_model else "WeSpeaker"
    print(f"  声纹模型: {model_name} ({vp.device})")

    # Run training
    print(f"\n{'='*60}")
    print(f"  开始{'增强' if enhance else '训练'}（与网页端完全相同的流程）")
    print(f"{'='*60}\n")

    if enhance:
        # Check existing voiceprint
        vp_path = os.path.join('data/voiceprints', f'{username}.pt')
        if not os.path.exists(vp_path):
            print("  ERROR: 未找到已有声纹，请先进行初始训练")
            return False
        success, msg, meta = vp.update_voiceprint(username, samples_b64)
    else:
        success, msg, meta = vp.register_voiceprint(username, samples_b64)

    if not success:
        print(f"\n  FAILED: {msg}")
        return False

    # Show results
    print(f"\n{'='*60}")
    print(f"  {'增强' if enhance else '训练'}完成!")
    print(f"{'='*60}\n")

    if meta:
        score = meta.get('quality_score', 0)
        # Quality bar
        bar_len = 30
        filled = int(score / 100 * bar_len)
        bar = '█' * filled + '░' * (bar_len - filled)

        if score >= 80:
            level = "优质"
        elif score >= 60:
            level = "良好"
        elif score >= 40:
            level = "一般"
        else:
            level = "较差"

        print(f"  质量分数: [{bar}] {score}/100 ({level})")
        print(f"  版本:     v{meta.get('version', '?')}")
        print(f"  训练样本: {meta.get('training_samples', 0)} 段")
        print(f"  增强嵌入: {meta.get('augmented_samples', 0)} 个")
        print(f"  有效嵌入: {meta.get('valid_samples', 0)} 个")
        print(f"  离群移除: {meta.get('outliers_removed', 0)} 个")

    vp_path = os.path.join('data/voiceprints', f'{username}.pt')
    if os.path.exists(vp_path):
        print(f"\n  声纹文件: {vp_path} ({os.path.getsize(vp_path)} bytes)")

    # Check saved training samples
    ts_dir = 'data/train_samples'
    if os.path.isdir(ts_dir):
        folders = sorted([d for d in os.listdir(ts_dir) if d.startswith(f'{username}_')])
        if folders:
            print(f"  训练素材: {os.path.join(ts_dir, folders[-1])}/")

    print(f"\n  声纹已导入项目，可直接在网页端使用")

    # If quality is low, give advice
    if meta and meta.get('quality_score', 0) < 60:
        print(f"\n  TIP: 质量偏低，建议:")
        print(f"    - 使用更清晰的录音（低底噪、无回声）")
        print(f"    - 每段录音 5-10 秒，内容不同")
        print(f"    - 提供 3 段以上录音")
        print(f"    - 训练后可用 --enhance 再次增强")

    return True


def main():
    parser = argparse.ArgumentParser(
        description='离线声纹训练脚本（与网页端效果一致）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  %(prog)s zhangxin rec1.wav rec2.wav rec3.wav     初始训练（3段录音）
  %(prog)s zhangxin voice/*.wav                     使用通配符
  %(prog)s zhangxin rec4.wav rec5.wav --enhance     在已有声纹上增强
  %(prog)s --list                                   查看已有用户和声纹状态
        """)
    parser.add_argument('username', nargs='?', help='用户名')
    parser.add_argument('audio_files', nargs='*', help='音频文件路径 (WAV/MP3/FLAC/OGG等)')
    parser.add_argument('--enhance', action='store_true', help='增强模式（在已有声纹基础上增强）')
    parser.add_argument('--list', action='store_true', help='列出所有用户和声纹状态')
    args = parser.parse_args()

    if args.list:
        _project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        os.chdir(_project_root)
        sys.path.insert(0, _project_root)
        from app import storage
        from app.managers.user_manager import UserManager
        storage.init_db()
        um = UserManager()
        users = um.get_users()
        if not users:
            print("暂无用户")
            return
        print(f"\n{'用户':<15} {'声纹状态':<10} {'质量':<8} {'版本':<12} {'训练时间'}")
        print("-" * 70)
        for u in users:
            details = um.get_user_details(u)
            vp = details.get('voiceprints') if details else None
            if vp and vp.get('status') == 'active':
                print(f"{u:<15} {'已注册':<10} {vp.get('quality_score', '-')}/100 "
                      f"{vp.get('version', '-'):<12} {vp.get('last_updated', '-')[:19]}")
            else:
                print(f"{u:<15} {'未注册':<10} {'-':<8} {'-':<12} {'-'}")
        print()
        return

    if not args.username:
        parser.print_help()
        return

    if not args.audio_files:
        print(f"ERROR: 请提供至少一个音频文件")
        print(f"用法: python {sys.argv[0]} {args.username} 录音1.wav [录音2.wav ...]")
        return

    # Validate files exist
    valid_files = []
    for f in args.audio_files:
        if os.path.isfile(f):
            valid_files.append(f)
        else:
            print(f"WARNING: 文件不存在: {f}")

    if not valid_files:
        print("ERROR: 没有有效的音频文件")
        return

    # Validate username
    _project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.chdir(_project_root)
    sys.path.insert(0, _project_root)
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(args.username):
        print(f"ERROR: 用户名 '{args.username}' 不合法（仅支持中文、字母、数字、下划线）")
        return

    success = train(args.username, valid_files, enhance=args.enhance)
    sys.exit(0 if success else 1)


if __name__ == '__main__':
    main()
