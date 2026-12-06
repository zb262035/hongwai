"""Voice Activity Detection using Silero VAD with energy-based fallback."""
import logging
import os
import threading

import numpy as np

from app.config import SILERO_VAD_THRESHOLD

logger = logging.getLogger(__name__)

_silero_model = None
_silero_utils = None
_load_lock = threading.Lock()


def _load_silero():
    """Lazily load Silero VAD model from local project directory."""
    global _silero_model, _silero_utils
    with _load_lock:
        if _silero_model is not None:
            return True
        try:
            import torch

            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            jit_path = os.path.join(base_dir, 'models', 'vad', 'silero_vad.jit')

            if os.path.exists(jit_path):
                _silero_model = torch.jit.load(jit_path, map_location='cpu')
                _silero_model.eval()
                logger.info(f"Silero VAD loaded from local: {jit_path}")
            else:
                logger.info("Local Silero VAD not found, loading from torch hub...")
                _silero_model, _ = torch.hub.load(
                    repo_or_dir='snakers4/silero-vad',
                    model='silero_vad',
                    trust_repo=True
                )
                logger.info("Silero VAD loaded from torch hub")

            _silero_utils = {
                'get_speech_ts': _get_speech_timestamps,
                'collect_chunks': _collect_chunks,
            }
            return True
        except Exception as e:
            print(f"\n  [WARNING] Silero VAD load failed: {e}")
            print(f"  [WARNING] Using energy-based fallback, accuracy will be lower\n")
            logger.warning(f"Failed to load Silero VAD: {e}, using energy-based fallback")
            return False


def _get_speech_timestamps(audio, model, sampling_rate=16000, threshold=0.5,
                           min_speech_duration_ms=250, min_silence_duration_ms=100,
                           window_size_samples=512, speech_pad_ms=30):
    """Extract speech timestamps from audio using Silero VAD model."""
    import torch
    if audio.dim() == 1:
        audio = audio.unsqueeze(0)

    speech_probs = []
    for i in range(0, audio.shape[1], window_size_samples):
        chunk = audio[:, i:i + window_size_samples]
        if chunk.shape[1] < window_size_samples:
            chunk = torch.nn.functional.pad(chunk, (0, window_size_samples - chunk.shape[1]))
        with torch.no_grad():
            prob = model(chunk, sampling_rate).item()
        speech_probs.append((i, prob))

    min_speech_samples = int(sampling_rate * min_speech_duration_ms / 1000)
    min_silence_samples = int(sampling_rate * min_silence_duration_ms / 1000)
    speech_pad_samples = int(sampling_rate * speech_pad_ms / 1000)

    segments = []
    in_speech = False
    speech_start = 0
    silence_start = 0

    for pos, prob in speech_probs:
        if prob >= threshold:
            if not in_speech:
                in_speech = True
                speech_start = max(0, pos - speech_pad_samples)
            silence_start = 0
        else:
            if in_speech:
                if silence_start == 0:
                    silence_start = pos
                if pos - silence_start >= min_silence_samples:
                    in_speech = False
                    end = min(audio.shape[1], pos + speech_pad_samples)
                    if end - speech_start >= min_speech_samples:
                        segments.append({'start': speech_start, 'end': end})

    if in_speech:
        end = min(audio.shape[1], audio.shape[1] + speech_pad_samples)
        if end - speech_start >= min_speech_samples:
            segments.append({'start': speech_start, 'end': end})

    return segments


def _collect_chunks(segments, audio):
    """Collect audio chunks from speech segments."""
    if not segments:
        return audio
    chunks = []
    for s in segments:
        chunks.append(audio[s['start']:s['end']])
    if not chunks:
        return audio
    return np.concatenate(chunks)


def is_speech(audio_np, sample_rate=16000, threshold=SILERO_VAD_THRESHOLD):
    """Check if audio contains speech using Silero VAD.

    Args:
        audio_np: numpy float32 array, mono, sample_rate Hz
        sample_rate: audio sample rate
        threshold: speech probability threshold (0.0-1.0)

    Returns:
        (has_speech: bool, speech_ratio: float)
    """
    if _load_silero():
        return _silero_is_speech(audio_np, sample_rate, threshold)
    return _energy_is_speech(audio_np)


def _silero_is_speech(audio_np, sample_rate, threshold):
    """Silero VAD based speech detection."""
    import torch
    try:
        audio_tensor = torch.from_numpy(audio_np).float()
        if audio_tensor.dim() == 1:
            audio_tensor = audio_tensor.unsqueeze(0)

        get_speech_ts = _silero_utils['get_speech_ts']
        speech_ts = get_speech_ts(audio_tensor, _silero_model,
                                   sampling_rate=sample_rate,
                                   threshold=threshold)

        if not speech_ts:
            return False, 0.0

        total_speech = sum(s['end'] - s['start'] for s in speech_ts)
        ratio = total_speech / len(audio_np)
        return ratio > 0.05, ratio
    except Exception as e:
        logger.warning(f"Silero VAD error: {e}, falling back to energy")
        return _energy_is_speech(audio_np)


def _energy_is_speech(audio_np):
    """Simple energy-based fallback VAD."""
    if len(audio_np) == 0:
        return False, 0.0

    frame_length = 400
    hop_length = 160

    num_frames = max(0, (len(audio_np) - frame_length) // hop_length + 1)
    if num_frames < 3:
        return False, 0.0

    energies = []
    for i in range(num_frames):
        start = i * hop_length
        frame = audio_np[start:start + frame_length]
        energies.append(np.mean(frame ** 2))

    threshold = np.percentile(energies, 25) * 2
    speech_frames = sum(1 for e in energies if e > threshold)
    ratio = speech_frames / num_frames

    return ratio > 0.15, ratio


def get_speech_segments(audio_np, sample_rate=16000, threshold=SILERO_VAD_THRESHOLD):
    """Extract speech segments from audio.

    Returns:
        list of (start_sample, end_sample) tuples
    """
    if _load_silero():
        return _silero_get_segments(audio_np, sample_rate, threshold)
    return _energy_get_segments(audio_np)


def _silero_get_segments(audio_np, sample_rate, threshold):
    import torch
    try:
        audio_tensor = torch.from_numpy(audio_np).float()
        if audio_tensor.dim() == 1:
            audio_tensor = audio_tensor.unsqueeze(0)

        get_speech_ts = _silero_utils['get_speech_ts']
        return get_speech_ts(audio_tensor, _silero_model,
                             sampling_rate=sample_rate,
                             threshold=threshold)
    except Exception:
        return _energy_get_segments(audio_np)


def _energy_get_segments(audio_np):
    """Energy-based segment extraction."""
    frame_length = 400
    hop_length = 160

    num_frames = max(0, (len(audio_np) - frame_length) // hop_length + 1)
    if num_frames < 3:
        return []

    energies = [np.mean(audio_np[i*hop_length:i*hop_length+frame_length] ** 2)
                for i in range(num_frames)]

    threshold = np.percentile(energies, 25) * 2

    segments = []
    in_speech = False
    start = 0

    for i, energy in enumerate(energies):
        if energy > threshold and not in_speech:
            in_speech = True
            start = i * hop_length
        elif energy <= threshold and in_speech:
            in_speech = False
            end = min(i * hop_length + frame_length, len(audio_np))
            if end - start > 1600:
                segments.append({'start': start, 'end': end})

    if in_speech:
        segments.append({'start': start, 'end': len(audio_np)})

    return segments


def remove_silence(audio_np, sample_rate=16000):
    """Remove silence from audio, keeping only speech segments.

    Returns:
        numpy array with only speech portions, or original if no speech detected
    """
    segments = get_speech_segments(audio_np, sample_rate)
    if not segments:
        return audio_np

    speech_parts = [audio_np[s['start']:s['end']] for s in segments
                    if s['end'] - s['start'] > 1600]

    if not speech_parts:
        return audio_np

    return np.concatenate(speech_parts)
