"""Time the production SenseVoice INT8 CPU path on existing 16 kHz WAV files."""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import time


def summarize(samples):
    ordered = sorted(samples)
    return {
        "samples": len(ordered),
        "median_ms": round(statistics.median(ordered), 1),
        "p95_ms": round(ordered[math.ceil(len(ordered) * .95) - 1], 1),
        "max_ms": round(ordered[-1], 1),
        "under_100ms": sum(ms < 100 for ms in ordered),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("wav", nargs="*", type=Path)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")

    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    import numpy as np
    import soundfile as sf
    from app.config import AUDIO_NORMALIZE_PEAK, SENSEVOICE_MODEL_DIR, TARGET_SAMPLE_RATE
    from app.managers.asr_engine import ASREngine

    paths = args.wav or [Path(SENSEVOICE_MODEL_DIR) / "asr_example_zh.wav"]
    waves = []
    for path in paths:
        samples, rate = sf.read(path, dtype="float32", always_2d=True)
        if rate != TARGET_SAMPLE_RATE or not len(samples):
            parser.error("all WAV files must be nonempty and sampled at 16 kHz")
        mono = samples[:, 0].copy()
        peak = float(np.max(np.abs(mono)))
        if peak > 0:
            mono *= AUDIO_NORMALIZE_PEAK / peak
        if args.wav:
            waves.append(mono)
        else:
            long_sample = np.tile(mono, 2)
            waves.extend(long_sample[:round(rate * seconds)] for seconds in (.7, 1.3, 2, 3.1, 5, 8))

    engine = ASREngine()
    engine.current_model = "sensevoice-int8"
    engine.load_asr_model()
    if not engine._model_loaded.get(engine.current_model):
        raise SystemExit("SenseVoice INT8 could not be loaded")
    providers = engine.asr_model.encoder.session.get_providers()
    if providers != ["CPUExecutionProvider"]:
        raise SystemExit("Benchmark expected CPUExecutionProvider")

    expected = [engine.transcribe(None, wave) for wave in waves]
    timings = [[] for _ in waves]
    stable = 0
    nonempty = 0
    for _ in range(args.rounds):
        for index, wave in enumerate(waves):
            start = time.perf_counter()
            text = engine.transcribe(None, wave)
            timings[index].append((time.perf_counter() - start) * 1000)
            stable += text == expected[index]
            nonempty += bool(text)
    print(json.dumps({
        "providers": providers,
        "waveforms": len(waves),
        "duration_range_s": [round(n / TARGET_SAMPLE_RATE, 2) for n in
                             (min(map(len, waves)), max(map(len, waves)))],
        "inference": summarize([ms for group in timings for ms in group]),
        "stable_text": stable,
        "nonempty_text": nonempty,
        "by_duration": {str(seconds): summarize([ms for wave, group in zip(waves, timings)
                                                  if len(wave) <= seconds * TARGET_SAMPLE_RATE for ms in group])
                        for seconds in (2, 3.1, 5, 8) if any(len(wave) <= seconds * TARGET_SAMPLE_RATE for wave in waves)},
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
