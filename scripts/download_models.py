#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Download / rebuild the local offline model directory (models/).

Run this ON A NETWORKED machine to prepare an offline deployment, then copy the
whole project (including models/) to the target machine. Idempotent — existing
files are skipped, so it is safe to re-run to fetch missing pieces only.

Auto-downloaded here:
  - ERes2NetV2 voiceprint (ModelScope iic/speech_eres2netv2_sv_zh-cn_16k-common)
  - CAM++ voiceprint      (ModelScope iic/speech_campplus_sv_zh-cn_16k-common)
  - Vosk full + small     (alphacephei.com)
  - Silero VAD v6         (PyPI wheel silero-vad, model files extracted)

Manual (see docs/deployment.md for step-by-step):
  - SenseVoice ONNX  (ModelScope iic/speech_sensevoice_small_asr_none-zh-cn-16k-common-vocab8404-pytorch)
  - WeSpeaker ONNX   (github.com/wenet-e2e/wespeaker)
"""
import os
import sys
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = PROJECT_ROOT / "models"


def ok(msg):
    print(f"[OK] {msg}")


def skip(msg):
    print(f"[SKIP] {msg} (already present)")


def fail(msg):
    print(f"[FAIL] {msg}")


def download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  downloading {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    urllib.request.urlretrieve(url, tmp)
    shutil.move(str(tmp), str(dest))
    ok(f"saved {dest.relative_to(PROJECT_ROOT)} ({dest.stat().st_size / 1e6:.0f} MB)")


def get_eres2netv2():
    dest = MODELS_DIR / "eres2netv2" / "eres2netv2_cn_common.ckpt"
    if dest.is_file() and dest.stat().st_size > 0:
        return skip("ERes2NetV2")
    try:
        from modelscope.hub.snapshot_download import snapshot_download
        cache_dir = snapshot_download("iic/speech_eres2netv2_sv_zh-cn_16k-common")
        src = Path(cache_dir) / "pretrained_eres2netv2.ckpt"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(src), str(dest))
        ok(f"ERes2NetV2 -> {dest.name}")
    except Exception as e:
        fail(f"ERes2NetV2: {e} (需要 modelscope 包和网络)")


def get_campplus():
    dest = MODELS_DIR / "campplus" / "campplus_cn_common.bin"
    if dest.is_file() and dest.stat().st_size > 0:
        return skip("CAM++")
    try:
        from modelscope.hub.snapshot_download import snapshot_download
        cache_dir = snapshot_download("iic/speech_campplus_sv_zh-cn_16k-common",
                                      revision="v1.0.0")
        src = Path(cache_dir) / "campplus_cn_common.bin"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(src), str(dest))
        ok(f"CAM++ -> {dest.name}")
    except Exception as e:
        fail(f"CAM++: {e} (需要 modelscope 包和网络)")


def get_vosk():
    for name in ("vosk-model-cn-0.22", "vosk-model-small-cn-0.22"):
        target = MODELS_DIR / "vosk" / name
        if (target / "am" / "final.mdl").is_file():
            skip(f"Vosk {name}")
            continue
        url = f"https://alphacephei.com/vosk/models/{name}.zip"
        try:
            with tempfile.TemporaryDirectory() as td:
                zpath = Path(td) / f"{name}.zip"
                print(f"  downloading {url} (~1.4 GB for full model)")
                urllib.request.urlretrieve(url, zpath)
                with zipfile.ZipFile(str(zpath)) as z:
                    z.extractall(str(MODELS_DIR / "vosk"))
                ok(f"Vosk {name} extracted")
        except Exception as e:
            fail(f"Vosk {name}: {e}")


def get_silero():
    jit = MODELS_DIR / "vad" / "silero_vad.jit"
    if jit.is_file() and jit.stat().st_size > 0:
        return skip("Silero VAD")
    # Model files ship inside the PyPI wheel — no GitHub access needed
    url = "https://pypi.org/pypi/silero-vad/json"
    try:
        import json
        with urllib.request.urlopen(url, timeout=30) as r:
            wheel_url = json.load(r)["urls"][0]["url"]
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "silero_vad.whl"
            urllib.request.urlretrieve(wheel_url, zpath)
            with zipfile.ZipFile(str(zpath)) as z:
                for member in z.namelist():
                    if member.startswith("silero_vad/data/"):
                        z.extract(member, str(td))
                src = Path(td) / "silero_vad" / "data"
                (MODELS_DIR / "vad").mkdir(parents=True, exist_ok=True)
                for f in src.iterdir():
                    shutil.copy(str(f), str(MODELS_DIR / "vad" / f.name))
                ok("Silero VAD (from PyPI wheel)")
    except Exception as e:
        fail(f"Silero VAD: {e}")


def get_fsmn_vad():
    dest = MODELS_DIR / "fsmn-vad" / "model.pt"
    if dest.is_file() and dest.stat().st_size > 0:
        return skip("FSMN-VAD")
    try:
        from modelscope.hub.snapshot_download import snapshot_download
        cache_dir = snapshot_download("iic/speech_fsmn_vad_zh-cn-16k-common-pytorch")
        dest.parent.mkdir(parents=True, exist_ok=True)
        for name in ("model.pt", "config.yaml", "am.mvn", "configuration.json"):
            src = Path(cache_dir) / name
            if src.is_file():
                shutil.copy(str(src), str(dest.parent / name))
        ok("FSMN-VAD (streaming sentence endpointing)")
    except Exception as e:
        fail(f"FSMN-VAD: {e} (需要 modelscope 包和网络)")


def get_kws():
    dest = MODELS_DIR / "kws" / "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23" / "tokens.txt"
    if dest.is_file():
        return skip("KWS (sherpa-onnx zipformer zh-14M)")
    url = ("https://modelscope.cn/models/ZhaoChaoqun/sherpa-onnx-asr-models"
           "/resolve/master/sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23.tar.bz2")
    try:
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "kws.tar.bz2"
            print(f"  downloading {url} (~74 MB)")
            urllib.request.urlretrieve(url, zpath)
            out = MODELS_DIR / "kws"
            out.mkdir(parents=True, exist_ok=True)
            with tarfile.open(str(zpath)) as t:
                t.extractall(str(out))
            ok("KWS (sherpa-onnx zipformer zh-14M, 口令热词旁路)")
    except Exception as e:
        fail(f"KWS: {e} (需要网络)")


def get_paraformer_streaming():
    out = MODELS_DIR / "paraformer-streaming-sherpa"
    dest = out / "sherpa-onnx-streaming-paraformer-bilingual-zh-en" / "tokens.txt"
    if dest.is_file():
        return skip("流式 Paraformer (sherpa-onnx, 实时字幕)")
    url = ("https://modelscope.cn/models/ZhaoChaoqun/sherpa-onnx-asr-models"
           "/resolve/master/sherpa-onnx-streaming-paraformer-bilingual-zh-en.tar.bz2")
    try:
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "pf.tar.bz2"
            print(f"  downloading {url} (~226 MB)")
            urllib.request.urlretrieve(url, zpath)
            out.mkdir(parents=True, exist_ok=True)
            with tarfile.open(str(zpath)) as t:
                t.extractall(str(out))
            ok("流式 Paraformer (sherpa-onnx, 实时字幕旁路)")
    except Exception as e:
        fail(f"流式 Paraformer: {e} (需要网络)")


def check_manual():
    """These two need manual placement — print guidance."""
    sv = MODELS_DIR / "sensevoice"
    needed = ["am.mvn", "embedding.npy", "sense-voice-encoder.onnx",
              "chn_jpn_yue_eng_ko_spectok.bpe.model"]
    if all((sv / f).is_file() for f in needed):
        skip("SenseVoice")
    else:
        print("[MANUAL] SenseVoice ONNX 缺失 — 从 ModelScope 下载:")
        print("         https://www.modelscope.cn/models/iic/speech_sensevoice_small_asr_none-zh-cn-16k-common-vocab8404-pytorch")
        print(f"         将 {', '.join(needed)} 放入 models/sensevoice/")
    ws = MODELS_DIR / "wespeaker" / "voxceleb_resnet34" / "voxceleb_resnet34_LM.onnx"
    if ws.is_file():
        skip("WeSpeaker")
    else:
        print("[MANUAL] WeSpeaker ONNX 缺失 — 从 https://github.com/wenet-e2e/wespeaker 下载")
        print("         voxceleb_resnet34_LM.onnx 放入 models/wespeaker/voxceleb_resnet34/")


def main():
    os.chdir(PROJECT_ROOT)
    MODELS_DIR.mkdir(exist_ok=True)
    print("=== 重建本地模型目录 (已存在的自动跳过) ===\n")
    get_silero()
    get_fsmn_vad()
    get_kws()
    get_paraformer_streaming()
    get_eres2netv2()
    get_campplus()
    get_vosk()
    check_manual()
    print("\n完成。离线部署: 整个项目目录(含 models/) + conda 环境一起拷贝即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
