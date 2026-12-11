"""Replay existing 16 kHz WAVs through SenseVoice without starting the app."""
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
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


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def gpu_snapshot(executable):
    if not executable:
        return []
    fields = ("index", "memory.used", "utilization.gpu", "clocks.sm", "temperature.gpu")
    try:
        output = subprocess.check_output(
            [executable, f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"],
            encoding="utf-8", timeout=2, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [dict(zip(fields, (item.strip() for item in row.split(",")))) for row in output.splitlines()]


def load_engine(backend):
    from app.managers.asr_engine import ASREngine

    engine = ASREngine(model_id="sensevoice-int8" if backend == "cpu" else "sensevoice")
    expected_provider = "CPUExecutionProvider" if backend == "cpu" else "CUDAExecutionProvider"
    engine.load_asr_model()
    if not engine._model_loaded.get(engine.current_model):
        raise SystemExit("SenseVoice could not be loaded")
    providers = engine.asr_model.encoder.session.get_providers()
    if providers[0] != expected_provider:
        raise SystemExit(f"Benchmark expected {expected_provider}, got {providers}")
    # Keep the same CUDA provider when a slow run is the phenomenon under study.
    engine._int8_fallback_unavailable = True
    return engine, providers


def time_stages(engine, phases):
    real_frontend = engine.asr_frontend.get_features
    real_model = engine.asr_model

    def frontend(wave):
        start = time.perf_counter()
        features = real_frontend(wave)
        phases["frontend_ms"] = round((time.perf_counter() - start) * 1000, 2)
        phases["feature_frames"] = len(features)
        return features

    def model(*args, **kwargs):
        start = time.perf_counter()
        text = real_model(*args, **kwargs)
        phases["encoder_decode_ms"] = round((time.perf_counter() - start) * 1000, 2)
        return text

    engine.asr_frontend.get_features = frontend
    engine.asr_model = model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("cpu", "cuda"), default="cpu")
    limit = parser.add_mutually_exclusive_group()
    limit.add_argument("--rounds", type=int)
    limit.add_argument("--seconds", type=float, help="Replay duration measured after setup.")
    parser.add_argument("--interval", type=float, default=0, help="Minimum seconds between inference starts.")
    parser.add_argument("--reload-after", type=float, help="Replace the session once at this elapsed second.")
    parser.add_argument("--trace", action="store_true", help="Emit phase timings as JSONL without transcript text.")
    parser.add_argument("--sweep-shapes", action="store_true", help="Vary default sample length from 0.7 to 8 seconds.")
    parser.add_argument("wav", nargs="*", type=Path)
    args = parser.parse_args()
    if args.rounds is not None and args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.seconds is not None and (not math.isfinite(args.seconds) or args.seconds <= 0):
        parser.error("--seconds must be finite and positive")
    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("--interval must be finite and nonnegative")
    if args.reload_after is not None and (args.seconds is None or not 0 < args.reload_after < args.seconds):
        parser.error("--reload-after must be positive and shorter than --seconds")
    if args.sweep_shapes and args.wav:
        parser.error("--sweep-shapes uses the default sample")

    if args.backend == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    import numpy as np
    import soundfile as sf
    from app.config import AUDIO_NORMALIZE_PEAK, SENSEVOICE_MODEL_DIR, TARGET_SAMPLE_RATE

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
            lengths = (.7, 1.3, 2, 3.1, 5, 8)
            if args.sweep_shapes:
                # Repeatable traversal of frame counts without trying every adjacent
                # length in one initial burst. Put a fixed reference in every group.
                lengths = tuple(.7 + .06 * ((37 * i) % 122) for i in range(122))
                lengths = tuple(seconds for i in range(0, len(lengths), 8)
                                for seconds in (1.3, 2, *lengths[i:i + 8]))
            waves.extend(long_sample[:round(rate * seconds)] for seconds in lengths)

    engine, providers = load_engine(args.backend)
    # Generated clips are prefixes of the same WAV. A repeated length
    # identifies the same input across the shape sweep and session reload.
    clip_ids = list(range(len(waves))) if args.wav else [len(wave) for wave in waves]
    expected = {}
    if not args.sweep_shapes:
        expected = {clip: engine.transcribe(None, wave) for clip, wave in zip(clip_ids, waves)}
    phases = {}
    if args.trace:
        time_stages(engine, phases)
        emit({"event": "start", "providers": providers, "waveforms": len(waves),
              "duration_s": args.seconds, "interval_s": args.interval})

    timings = [[] for _ in waves]
    batches = {1: [], 2: []}
    stable = 0
    comparisons = 0
    nonempty = 0
    current_session = 1
    count = 0
    started = time.perf_counter()
    deadline = started + args.seconds if args.seconds is not None else math.inf
    maximum = math.inf if args.seconds is not None else (args.rounds or 20) * len(waves)
    smi = shutil.which("nvidia-smi") if args.backend == "cuda" and args.trace else None
    next_probe = started
    while count < maximum and (start := time.perf_counter()) < deadline:
        if current_session == 1 and args.reload_after is not None and start - started >= args.reload_after:
            engine.unload_asr_model()
            del engine
            engine, _ = load_engine(args.backend)
            current_session = 2
            if args.trace:
                time_stages(engine, phases)
                emit({"event": "reload", "elapsed_s": round(time.perf_counter() - started, 3),
                      "reload_ms": round((time.perf_counter() - start) * 1000, 2)})
            start = time.perf_counter()
        index = count % len(waves)
        clip = clip_ids[index]
        wave = waves[index]
        phases.clear()
        text = engine.transcribe(None, wave)
        latency = (time.perf_counter() - start) * 1000
        timings[index].append(latency)
        batches[current_session].append(latency)
        if clip in expected:
            comparisons += 1
            stable += text == expected[clip]
        else:
            expected[clip] = text
        nonempty += bool(text)
        count += 1
        if args.trace:
            emit({"event": "sample", "elapsed_s": round(start - started, 3), "session": current_session,
                  "clip": clip, "audio_s": round(len(wave) / TARGET_SAMPLE_RATE, 3),
                  "total_ms": round(latency, 2), "nonempty": bool(text), **phases})
        if smi and start >= next_probe:
            emit({"event": "gpu", "elapsed_s": round(start - started, 3), "devices": gpu_snapshot(smi)})
            next_probe = start + 30
        if args.interval and count < maximum:
            remaining = min(deadline, start + args.interval) - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
    if not count:
        raise SystemExit("No timed inference was captured")
    emit({
        "event": "summary",
        "providers": providers,
        "waveforms": len(waves),
        "duration_range_s": [round(n / TARGET_SAMPLE_RATE, 2) for n in
                             (min(map(len, waves)), max(map(len, waves)))],
        "inference": summarize([ms for group in timings for ms in group]),
        "stable_text": stable,
        "text_comparisons": comparisons,
        "nonempty_text": nonempty,
        "by_session": {str(session): summarize(group) for session, group in batches.items() if group},
        "by_duration": {str(seconds): summarize([ms for wave, group in zip(waves, timings)
                                                  if len(wave) <= seconds * TARGET_SAMPLE_RATE for ms in group])
                        for seconds in (2, 3.1, 5, 8) if any(group and len(wave) <= seconds * TARGET_SAMPLE_RATE
                                                            for wave, group in zip(waves, timings))},
    })


if __name__ == "__main__":
    main()
