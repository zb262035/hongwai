"""Extensible, model-independent audio inputs and cross-track energy arbitration."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from dataclasses import asdict, dataclass, fields
import math
import queue
from concurrent.futures import Future
from functools import wraps
import threading
import time
from typing import Any, Callable, Literal

import numpy as np

from app.storage import is_valid_channel_mode


class _PortAudioThread:
    def __init__(self):
        self.tasks = queue.Queue()
        self.thread = threading.Thread(target=self._run, name='portaudio-worker', daemon=True)
        self.thread.start()

    def _run(self):
        while True:
            future, fn, args, kwargs = self.tasks.get()
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)

    def call(self, fn, *args, **kwargs):
        if threading.current_thread() is self.thread:
            return fn(*args, **kwargs)
        future = Future()
        self.tasks.put((future, fn, args, kwargs))
        return future.result()


_portaudio = _PortAudioThread()
_sounddevice = None
_active_stream_count = 0  # Accessed only on portaudio-worker.


def run_on_portaudio_thread(fn, *args, **kwargs):
    return _portaudio.call(fn, *args, **kwargs)


def _change_active_stream_count(delta):
    global _active_stream_count
    _active_stream_count += delta


def _load_sounddevice():
    global _sounddevice
    if _sounddevice is None:
        import sounddevice
        _sounddevice = sounddevice
    return _sounddevice


def get_sounddevice():
    return run_on_portaudio_thread(_load_sounddevice)


def sounddevice_available():
    try:
        get_sounddevice()
        return True
    except ImportError:
        return False


def _portaudio_method(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        if self._use_worker:
            return run_on_portaudio_thread(fn, self, *args, **kwargs)
        return fn(self, *args, **kwargs)
    return call


@dataclass(frozen=True)
class AudioTrackConfig:
    track_id: str
    label: str
    adapter: str = 'sounddevice'
    device_name: str = ''
    device_index: int | None = None
    hostapi: str = ''
    channel_mode: str = 'mono'
    gain: float = 1.0
    candidate_users: tuple[str, ...] = ()
    verify_voiceprint: bool = False
    enabled: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> AudioTrackConfig:
        values = {f.name: d[f.name] for f in fields(cls) if f.name in d}
        values['candidate_users'] = tuple(values.get('candidate_users', ()))
        return cls(**values)

    def to_dict(self) -> dict:
        result = asdict(self)
        result['candidate_users'] = list(self.candidate_users)
        return result

    @property
    def routing_mode(self) -> str:
        if not self.candidate_users:
            return 'open'
        if len(self.candidate_users) >= 2:
            return 'scoped_group'
        return 'pinned_verify' if self.verify_voiceprint else 'pinned_direct'


@dataclass(frozen=True)
class TrackUtterance:
    audio: np.ndarray
    track_id: str
    adapter: str
    candidate_users: tuple[str, ...]
    verify_voiceprint: bool
    started_at: float
    ended_at: float
    rms: float
    peak: float
    snr_db: float
    audio_id: str


@dataclass
class TrackRuntimeStatus:
    track_id: str
    label: str
    adapter: str
    routing_mode: str
    status: Literal['stopped', 'running', 'reconnecting', 'error'] = 'stopped'
    device_resolved: str = ''
    samplerate: int = 16000
    level: int = 0
    peak: float = 0.0
    clipping: bool = False
    noise_floor_rms: float = 1e-5
    snr_db: float = 0.0
    utterances_count: int = 0
    bleed_suppressed_count: int = 0
    last_error: str = ''


def required_channel_count(channel_mode: str) -> int:
    if not is_valid_channel_mode(channel_mode):
        raise ValueError('invalid channel_mode')
    return 2 if channel_mode == 'right' else int(channel_mode[3:]) + 1 if channel_mode.startswith('ch:') else 1


def extract_channel(indata: np.ndarray, channel_mode: str,
                    gain: float = 1.0) -> tuple[np.ndarray, float, bool]:
    required = required_channel_count(channel_mode)
    data = np.asarray(indata, dtype=np.float32)
    if data.ndim == 1:
        data = data[:, None]
    if data.ndim != 2 or data.shape[1] < required:
        raise ValueError('channel out of range')
    samples = data.mean(axis=1) if channel_mode == 'mono' else data[:, required - 1]
    raw_peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    return np.ascontiguousarray(np.clip(samples * gain, -1, 1), dtype=np.float32), raw_peak, raw_peak >= 0.98


def resample_to_16k(samples: np.ndarray, orig_sr: int, target_sr: int = 16000) -> np.ndarray:
    if orig_sr <= 0 or target_sr <= 0:
        raise ValueError('sample rates must be positive')
    data = np.asarray(samples, dtype=np.float32)
    if data.ndim != 1:
        raise ValueError('samples must be mono')
    if orig_sr == target_sr or not data.size:
        return np.ascontiguousarray(data)
    if orig_sr == 48000 and target_sr == 16000:
        return np.ascontiguousarray(np.convolve(data, np.ones(3) / 3, mode='same')[::3], dtype=np.float32)
    count = round(len(data) * target_sr / orig_sr)
    return np.ascontiguousarray(np.interp(np.arange(count) * orig_sr / target_sr,
                                         np.arange(len(data)), data), dtype=np.float32)


class CrossTrackBleedArbiter:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._frames: dict[str, deque] = {}
        self._noise: dict[str, float] = {}
        self._elevated_streak: dict[str, int] = {}

    def record_frame(self, track_id: str, timestamp: float, rms: float,
                     speaking: bool) -> tuple[float, float]:
        if not all(math.isfinite(x) for x in (timestamp, rms)) or rms < 0:
            raise ValueError('invalid energy frame')
        with self._lock:
            noise = self._noise.get(track_id, max(1e-5, min(rms, 0.2)))
            streak = self._elevated_streak.get(track_id, 0)
            # Track background floor downward immediately; upward on quiet frames immediately;
            # on loud non-speaking frames hold off for 10 frames (~1s) so speech onset does not
            # inflate the floor, then adapt smoothly if persistent fan/room noise increased.
            if rms < noise:
                streak = 0
                alpha = 0.05 if not speaking else 0.005
            elif not speaking and rms <= noise * 2.5:
                streak = 0
                alpha = 0.05
            elif not speaking:
                streak += 1
                alpha = 0.05 if streak >= 10 else 0.0
            else:
                streak = 0
                alpha = 0.0
            self._elevated_streak[track_id] = streak
            noise = max(1e-5, min(0.2, noise + alpha * (rms - noise)))
            self._noise[track_id] = noise
            snr = 20 * math.log10(max(rms, 1e-5) / noise)
            frames = self._frames.setdefault(track_id, deque(maxlen=200))
            frames.append((timestamp, snr, rms, speaking))
            while frames and frames[0][0] < timestamp - 15:
                frames.popleft()
            return noise, snr

    @staticmethod
    def _envelope_correlation(a_frames: list[tuple[float, float]],
                              b_frames: list[tuple[float, float]]) -> float | None:
        if len(a_frames) < 4 or len(b_frames) < 4:
            return None
        ta = np.array([t for t, _ in a_frames], dtype=np.float64)
        ra = np.array([r for _, r in a_frames], dtype=np.float64)
        tb = np.array([t for t, _ in b_frames], dtype=np.float64)
        rb = np.array([r for _, r in b_frames], dtype=np.float64)
        t_start = max(float(ta[0]), float(tb[0]))
        t_end = min(float(ta[-1]), float(tb[-1]))
        if t_end <= t_start:
            return None
        grid = np.linspace(t_start, t_end, min(max(len(a_frames), len(b_frames)), 40))
        va = np.interp(grid, ta, ra)
        vb = np.interp(grid, tb, rb)
        if float(np.std(va)) <= 1e-6 or float(np.std(vb)) <= 1e-6:
            return None
        corr = float(np.corrcoef(va, vb)[0, 1])
        return corr if math.isfinite(corr) else None

    def should_suppress(self, track_id: str, started_at: float, ended_at: float,
                        segment_snr_db: float, *, enabled: bool = True, window_ms: int = 200,
                        snr_margin_db: float = 6.0, min_envelope_corr: float = 0.45,
                        strong_speaker_snr_db: float = 18.0,
                        turn_taking: bool = False) -> tuple[bool, str | None, float]:
        if not enabled:
            return False, None, 0.0
        window = window_ms / 1000
        with self._lock:
            if turn_taking:
                return self._overlapping_source(track_id, started_at, ended_at, window, snr_margin_db)
            own_env = [(t, r) for t, _s, r, _sp in self._frames.get(track_id, ())
                       if started_at - window <= t <= ended_at + window]
            contenders = {}
            contender_envs = {}
            for other, frames in self._frames.items():
                if other == track_id:
                    continue
                matched = [(t, s, r) for t, s, r, speaking in frames
                           if started_at - window <= t <= ended_at + window and (speaking or s >= 6)]
                if matched:
                    contenders[other] = float(np.percentile([s for _, s, _ in matched], 75))
                    contender_envs[other] = [(t, r) for t, _, r in matched]
            if not contenders:
                return False, None, 0.0
            winner = max(contenders, key=contenders.get)
            margin = contenders[winner] - segment_snr_db
            if margin <= snr_margin_db:
                return False, None, margin
            # Preserve distinct simultaneous strong speakers whose RMS envelopes are uncorrelated.
            if segment_snr_db >= strong_speaker_snr_db:
                corr = self._envelope_correlation(own_env, contender_envs.get(winner, []))
                if corr is not None and corr < min_envelope_corr:
                    return False, None, margin
            return True, winner, margin

    def _overlapping_source(self, track_id, start, end, window, required_margin):
        """Only suppress a copy when another mic dominates most voiced frames."""
        own = [(t, snr) for t, snr, _, _ in self._frames.get(track_id, ())
               if start < t <= end and snr >= 6]
        if not own:
            return False, None, 0.0
        # Both capture paths timestamp 100 ms chunks. Align to the nearest frame
        # without letting the previous speaker's tail win the next turn.
        tolerance = min(window, 0.05)
        winner = None
        best_margin = required_margin
        for other, frames in self._frames.items():
            if other == track_id:
                continue
            peers = [(t, snr) for t, snr, _, _ in frames
                     if start - tolerance <= t <= end + tolerance and snr >= 6]
            if not peers:
                continue
            margins = []
            for timestamp, snr in own:
                nearest, level = min(peers, key=lambda frame: abs(frame[0] - timestamp))
                if abs(nearest - timestamp) <= tolerance:
                    margins.append(level - snr)
            if sum(delta > required_margin for delta in margins) * 2 <= len(own):
                continue
            margin = float(np.median(margins))
            if margin > best_margin:
                winner, best_margin = other, margin
        return (True, winner, best_margin) if winner else (False, None, 0.0)

    def has_other_tracks(self, track_id: str) -> bool:
        with self._lock:
            return any(other != track_id and bool(frames) for other, frames in self._frames.items())

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()
            self._noise.clear()
            self._elevated_streak.clear()

    def remove_track(self, track_id: str) -> None:
        with self._lock:
            self._frames.pop(track_id, None)
            self._noise.pop(track_id, None)
            self._elevated_streak.pop(track_id, None)


FrameCallback = Callable[[str, np.ndarray, float, bool, float], None]
StatusCallback = Callable[[dict], None]


class TrackAdapter(ABC):
    adapter_name: str

    @abstractmethod
    def start(self, tracks: list[AudioTrackConfig], on_frame: FrameCallback,
              on_status: StatusCallback) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def list_statuses(self) -> list[dict]: ...


class TrackAdapterRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., TrackAdapter]] = {}
        self._lock = threading.Lock()

    def register(self, adapter_name: str, factory: Callable[..., TrackAdapter]) -> None:
        with self._lock:
            self._factories[adapter_name] = factory

    def create(self, adapter_name: str, **kwargs: Any) -> TrackAdapter:
        with self._lock:
            factory = self._factories[adapter_name]
        return factory(**kwargs)

    def available_adapters(self) -> list[str]:
        with self._lock:
            return sorted(self._factories)


class _StatusAdapter(TrackAdapter):
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._statuses: dict[str, TrackRuntimeStatus] = {}
        self._on_status: StatusCallback = lambda status: None

    def _update(self, track_id: str, **changes: Any) -> None:
        with self._lock:
            status = self._statuses[track_id]
            for name, value in changes.items():
                setattr(status, name, value)
            snapshot = asdict(status)
        self._on_status(snapshot)

    def list_statuses(self) -> list[dict]:
        with self._lock:
            return [asdict(s) for s in self._statuses.values()]

    def _configure(self, tracks: list[AudioTrackConfig], on_status: StatusCallback) -> None:
        self._on_status = on_status
        with self._lock:
            self._statuses = {t.track_id: TrackRuntimeStatus(t.track_id, t.label, t.adapter,
                              t.routing_mode) for t in tracks}


class SoundDeviceTrackAdapter(_StatusAdapter):
    adapter_name = 'sounddevice'

    def __init__(self, *, sd_module: Any = None) -> None:
        super().__init__()
        self._use_worker = sd_module is None
        self._sd = sd_module
        self._stop_event = threading.Event()
        self._monitor: threading.Thread | None = None
        self._groups: dict[int, dict] = {}
        self._unresolved: list[AudioTrackConfig] = []

    @_portaudio_method
    def _resolve(self, track: AudioTrackConfig) -> tuple[int, dict]:
        def _find():
            devices = self._sd.query_devices()
            candidates = [(i, d) for i, d in enumerate(devices) if d['max_input_channels'] > 0]
            def api(device: dict) -> str:
                return self._sd.query_hostapis(device['hostapi'])['name']
            if track.device_name:
                named = [(i, d) for i, d in candidates if d['name'] == track.device_name
                         and (api(d) != 'Windows WDM-KS' or track.hostapi == 'Windows WDM-KS')]
                exact = [(i, d) for i, d in named if api(d) == track.hostapi]
                preferred = [(i, d) for i, d in named if api(d) == 'Windows WASAPI']
                if exact or preferred or named:
                    return (exact or preferred or named)[0]
            index = track.device_index
            if index is None and not track.device_name:
                index = self._sd.default.device[0]
            for i, device in candidates:
                if i == index:
                    return i, device
            return None

        found = _find()
        if found is not None:
            return found
        if not _active_stream_count and hasattr(self._sd, '_terminate') and hasattr(self._sd, '_initialize'):
            try:
                self._sd._terminate()
                self._sd._initialize()
            except Exception:
                pass
            found = _find()
            if found is not None:
                return found
        raise ValueError('input device not found')

    @_portaudio_method
    def _bind(self, track: AudioTrackConfig) -> None:
        index, device = self._resolve(track)
        if required_channel_count(track.channel_mode) > device['max_input_channels']:
            self._update(track.track_id, status='error', last_error='insufficient input channels')
            return
        group = self._groups.setdefault(index, dict(device=device, tracks=[], stream=None,
                                                    channels=0, retry_at=0.0, backoff=1.0, failed=threading.Event()))
        group['tracks'].append(track)
        if group['stream'] is not None and required_channel_count(track.channel_mode) > group['channels']:
            group['failed'].set()

    def start(self, tracks: list[AudioTrackConfig], on_frame: FrameCallback,
              on_status: StatusCallback) -> None:
        self.stop()
        if self._sd is None:
            self._sd = get_sounddevice()
        selected = [t for t in tracks if t.enabled and t.adapter == self.adapter_name]
        self._configure(selected, on_status)
        self._on_frame = on_frame
        self._groups = {}
        self._unresolved = []
        self._stop_event.clear()
        for track in selected:
            try:
                self._bind(track)
            except Exception as exc:
                self._update(track.track_id, status='error', last_error=str(exc))
                self._unresolved.append(track)
        for index, group in tuple(self._groups.items()):
            self._open(index, group)
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True, name='audio-track-monitor')
        self._monitor.start()

    @_portaudio_method
    def _close(self, group: dict) -> None:
        if group.pop('counted', False):
            run_on_portaudio_thread(_change_active_stream_count, -1)
        stream, group['stream'] = group['stream'], None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    @_portaudio_method
    def _open(self, index: int, group: dict) -> None:
        self._close(group)
        group['failed'].clear()
        # Verify the physical device at `index` still matches every bound track's configured name
        # before opening; never silently capture a different mic after USB re-enumeration.
        group_key = index
        index = group.get('active_index', index)
        try:
            current_devices = self._sd.query_devices()
            if not (0 <= index < len(current_devices)):
                raise ValueError('device index no longer exists')
            live_dev = current_devices[index]
            for track in group['tracks']:
                if track.device_name and live_dev.get('name') != track.device_name:
                    raise ValueError('device name changed at index')
                if required_channel_count(track.channel_mode) > live_dev.get('max_input_channels', 0):
                    raise ValueError('insufficient input channels')
            group['device'] = live_dev
        except Exception as exc:
            tracks = list(group['tracks'])
            self._groups.pop(group_key, None)
            for track in tracks:
                self._update(track.track_id, status='reconnecting', last_error=str(exc))
                if track not in self._unresolved:
                    self._unresolved.append(track)
            return
        rate = int(group['device']['default_samplerate'])
        def callback(indata: np.ndarray, frames: int, timing: Any, flags: Any) -> None:
            if self._stop_event.is_set():
                return
            # Overflow means dropped input, whereas other stream flags require reopening.
            if flags and not getattr(flags, 'input_overflow', False):
                group['failed'].set()
                return
            timestamp = time.monotonic()
            for track in tuple(group['tracks']):
                try:
                    mono, peak, clipping = extract_channel(indata, track.channel_mode, track.gain)
                    pcm = resample_to_16k(mono, rate)
                    self._on_frame(track.track_id, pcm, peak, clipping, timestamp)
                    rms = float(np.sqrt(np.mean(pcm ** 2))) if pcm.size else 0.0
                    self._update(track.track_id, level=min(100, int(round(rms * 1500))),
                                 peak=peak, clipping=clipping)
                except Exception as exc:
                    self._update(track.track_id, status='error', last_error=str(exc))
        channels = max(required_channel_count(t.channel_mode) for t in group['tracks'])
        target_name = live_dev.get('name')
        priority = {'Windows WASAPI': 0, 'Windows DirectSound': 1, 'MME': 2}
        if any(t.hostapi == 'Windows WDM-KS' for t in group['tracks']):
            priority['Windows WDM-KS'] = 3
        alternatives = []
        if target_name:
            for candidate, dev in enumerate(current_devices):
                if candidate == index or dev.get('name') != target_name or dev.get('max_input_channels', 0) < channels:
                    continue
                api = self._sd.query_hostapis(dev['hostapi'])['name']
                if api in priority:
                    alternatives.append((priority[api], candidate, dev))
        attempts = [(index, live_dev)] + [(i, d) for _, i, d in sorted(alternatives)]
        for candidate, dev in attempts:
            rate = int(dev['default_samplerate'])
            try:
                stream = self._sd.InputStream(device=candidate, samplerate=rate,
                    channels=channels, dtype='float32', callback=callback)
                group['stream'] = stream
                stream.start()
                run_on_portaudio_thread(_change_active_stream_count, 1)
                group['counted'] = True
                group.update(device=dev, active_index=candidate, channels=channels, backoff=1.0)
                for track in group['tracks']:
                    self._update(track.track_id, status='running', last_error='', samplerate=rate,
                                 device_resolved=dev['name'])
                return
            except Exception as exc:
                error = str(exc)
                self._close(group)
        group['retry_at'] = time.monotonic() + group['backoff']
        group['backoff'] = min(8.0, group['backoff'] * 2)
        for track in group['tracks']:
            self._update(track.track_id, status='error', last_error=error)

    @_portaudio_method
    def _is_active(self, stream):
        try:
            return getattr(stream, 'active', True)
        except Exception:
            return False

    def _monitor_loop(self) -> None:
        next_resolve = time.monotonic() + 1.0
        while not self._stop_event.wait(0.1):
            now = time.monotonic()
            if self._unresolved and now >= next_resolve:
                pending, self._unresolved = self._unresolved, []
                for track in pending:
                    try:
                        self._bind(track)
                    except Exception as exc:
                        self._update(track.track_id, status='reconnecting', last_error=str(exc))
                        self._unresolved.append(track)
                next_resolve = now + 2.0
            for index, group in tuple(self._groups.items()):
                stream = group['stream']
                if stream is not None and (group['failed'].is_set() or not self._is_active(stream)):
                    self._close(group)
                    # Re-resolve tracks by configured name instead of blindly reusing stale index.
                    failed_tracks = list(group['tracks'])
                    self._groups.pop(index, None)
                    for track in failed_tracks:
                        self._update(track.track_id, status='reconnecting')
                        if track not in self._unresolved:
                            self._unresolved.append(track)
                    next_resolve = min(next_resolve, now + group['backoff'])
                    continue
                if group['stream'] is None and now >= group['retry_at']:
                    self._open(index, group)

    def stop(self) -> None:
        self._stop_event.set()
        if self._monitor is not None:
            self._monitor.join()
            self._monitor = None
        for group in self._groups.values():
            self._close(group)
        for track_id in tuple(self._statuses):
            self._update(track_id, status='stopped', level=0)


class BrowserTrackAdapter(_StatusAdapter):
    adapter_name = 'browser'

    def start(self, tracks: list[AudioTrackConfig], on_frame: FrameCallback,
              on_status: StatusCallback) -> None:
        selected = [t for t in tracks if t.adapter == self.adapter_name]
        if not selected:
            selected = [AudioTrackConfig('browser_default', 'Browser', adapter='browser')]
        self._configure([t for t in selected if t.enabled], on_status)
        self._on_frame = on_frame
        for track_id in tuple(self._statuses):
            self._update(track_id, status='running')

    def push_utterance(self, audio: np.ndarray, *, track_id: str = 'browser_default',
                       samplerate: int = 16000, timestamp: float | None = None) -> None:
        with self._lock:
            status = self._statuses.get(track_id)
            if status is None or status.status != 'running':
                raise ValueError('browser track is not running')
            count = status.utterances_count + 1
        mono, peak, clipping = extract_channel(audio, 'mono')
        pcm = resample_to_16k(mono, samplerate)
        self._on_frame(track_id, pcm, peak, clipping, time.monotonic() if timestamp is None else timestamp)
        rms = float(np.sqrt(np.mean(pcm ** 2))) if pcm.size else 0.0
        self._update(track_id, utterances_count=count, peak=peak, clipping=clipping,
                     level=min(100, int(round(rms * 1500))))

    def stop(self) -> None:
        for track_id in tuple(self._statuses):
            self._update(track_id, status='stopped', level=0)


DEFAULT_TRACK_ADAPTER_REGISTRY = TrackAdapterRegistry()
DEFAULT_TRACK_ADAPTER_REGISTRY.register('sounddevice', SoundDeviceTrackAdapter)
DEFAULT_TRACK_ADAPTER_REGISTRY.register('browser', BrowserTrackAdapter)


def list_sounddevice_inputs(*, sd_module: Any = None, include_all: bool = False,
                            refresh: bool = False) -> list[dict]:
    """Enumerate available audio input devices with stable names and channel counts."""
    if sd_module is None:
        return run_on_portaudio_thread(
            lambda: list_sounddevice_inputs(sd_module=get_sounddevice(),
                include_all=include_all, refresh=refresh))
    sd = sd_module
    if refresh and not _active_stream_count:
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    raw = []
    for idx, d in enumerate(devices):
        ch = int(d.get('max_input_channels', 0) or 0)
        if ch <= 0:
            continue
        api_idx = int(d.get('hostapi', 0) or 0)
        api_name = hostapis[api_idx]['name'] if 0 <= api_idx < len(hostapis) else ''
        name = str(d.get('name', ''))
        if not include_all:
            low = name.lower()
            if any(skip in low for skip in ('microsoft sound mapper', '声音映射器', '主声音捕获', 'stereo mix', '立体声混音')):
                continue
        raw.append({
            'index': idx,
            'name': name,
            'hostapi': api_name,
            'max_input_channels': ch,
            'default_samplerate': int(d.get('default_samplerate', 16000) or 16000),
        })
    if include_all:
        return raw
    # Deduplicate by device name, preferring Windows WASAPI for lowest latency & true multi-channel.
    by_name: dict[str, dict] = {}
    priority = {'Windows WASAPI': 0, 'Windows WDM-KS': 1, 'Windows DirectSound': 2, 'MME': 3}
    for item in raw:
        key = item['name']
        cur = by_name.get(key)
        if cur is None or priority.get(item['hostapi'], 9) < priority.get(cur['hostapi'], 9):
            by_name[key] = item
    return list(by_name.values())


def capture_sounddevice_ambient(
    *,
    duration_s: float = 5.0,
    target_sr: int = 16000,
    track: AudioTrackConfig | None = None,
    legacy_device_index: int | None = None,
    sd_module: Any = None,
    refresh: bool = True,
) -> tuple[np.ndarray, str, str]:
    """Capture mono ambient noise at target_sr using the runtime mic's native rate/channels."""
    if sd_module is None:
        return run_on_portaudio_thread(
            lambda: capture_sounddevice_ambient(
                duration_s=duration_s,
                target_sr=target_sr,
                track=track,
                legacy_device_index=legacy_device_index,
                sd_module=get_sounddevice(),
                refresh=refresh,
            )
        )
    sd = sd_module
    if refresh and not _active_stream_count:
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()

    def _api_name(dev: dict) -> str:
        api_idx = int(dev.get('hostapi', 0) or 0)
        return hostapis[api_idx]['name'] if 0 <= api_idx < len(hostapis) else ''

    channel_mode = track.channel_mode if track is not None else 'mono'
    gain = float(track.gain) if track is not None else 1.0
    min_channels = required_channel_count(channel_mode)

    attempts: list[tuple[int, dict, str]] = []
    seen_indices: set[int] = set()

    def _add_candidate(idx: int, dev: dict) -> None:
        if idx in seen_indices:
            return
        if int(dev.get('max_input_channels', 0) or 0) < min_channels:
            return
        seen_indices.add(idx)
        attempts.append((idx, dev, _api_name(dev)))

    if track is not None and track.device_name:
        priority = {'Windows WASAPI': 0, 'Windows DirectSound': 1, 'MME': 2}
        if track.hostapi == 'Windows WDM-KS':
            priority['Windows WDM-KS'] = 3
        named: list[tuple[int, int, int, dict]] = []
        for idx, dev in enumerate(devices):
            if dev.get('name') != track.device_name:
                continue
            if int(dev.get('max_input_channels', 0) or 0) < min_channels:
                continue
            api = _api_name(dev)
            if api not in priority:
                continue
            exact_rank = 0 if (track.hostapi and api == track.hostapi) else 1
            named.append((exact_rank, priority[api], idx, dev))
        for _, _, idx, dev in sorted(named):
            _add_candidate(idx, dev)
        if not attempts:
            raise ValueError(f"未找到可用输入设备: {track.device_name}")
    else:
        if track is not None and track.device_index is not None and 0 <= track.device_index < len(devices):
            _add_candidate(track.device_index, devices[track.device_index])
        if legacy_device_index is not None and 0 <= legacy_device_index < len(devices):
            _add_candidate(legacy_device_index, devices[legacy_device_index])
        default_in = getattr(getattr(sd, 'default', None), 'device', (None, None))[0]
        if default_in is not None and 0 <= int(default_in) < len(devices):
            _add_candidate(int(default_in), devices[int(default_in)])
        if not attempts:
            for idx, dev in enumerate(devices):
                if int(dev.get('max_input_channels', 0) or 0) >= min_channels:
                    _add_candidate(idx, dev)
                    break
        if not attempts:
            raise ValueError('未找到可用输入音频设备')

    last_error: Exception | None = None
    for idx, dev, api in attempts:
        native_sr = int(dev.get('default_samplerate', target_sr) or target_sr)
        if native_sr <= 0:
            native_sr = target_sr
        max_ch = int(dev.get('max_input_channels', 1) or 1)
        ch_options = [min_channels]
        if min_channels == 1 and max_ch >= 2:
            ch_options.append(2)
        sr_options = [native_sr] if native_sr == target_sr else [native_sr, target_sr]
        for sr in sr_options:
            for ch in ch_options:
                blocksize = max(256, int(round(sr * 0.03)))
                total = max(blocksize, int(round(sr * duration_s)))
                try:
                    chunks: list[np.ndarray] = []
                    got = 0
                    with sd.InputStream(device=idx, samplerate=sr, channels=ch,
                                        dtype='float32', blocksize=blocksize) as stream:
                        while got < total:
                            need = min(blocksize, total - got)
                            data, _ = stream.read(need)
                            arr = np.asarray(data, dtype=np.float32)
                            if arr.size == 0:
                                break
                            mono, _, _ = extract_channel(arr, channel_mode, gain)
                            chunks.append(mono)
                            got += len(mono)
                    if not chunks:
                        raise RuntimeError('未采集到音频帧')
                    raw_audio = np.concatenate(chunks)
                    audio_16k = resample_to_16k(raw_audio, sr, target_sr)
                    return audio_16k, str(dev.get('name', f'device#{idx}')), api
                except Exception as exc:
                    last_error = exc
    raise RuntimeError(str(last_error or '无法打开输入音频设备'))


class _EnergyFallbackVad:
    """Lightweight streaming energy VAD used when FSMN-VAD model is unavailable."""
    chunk_samples = 1600  # 100ms at 16kHz

    def __init__(self, *, threshold_rms: float = 0.012, end_silence_chunks: int = 4) -> None:
        self._threshold = threshold_rms
        self._end_silence = end_silence_chunks
        self._open = False
        self._silence = 0
        self._samples = 0

    def reset(self) -> None:
        self._open = False
        self._silence = 0
        self._samples = 0

    def feed(self, chunk: np.ndarray, is_final: bool = False) -> list[tuple[str, int]]:
        events: list[tuple[str, int]] = []
        rms = float(np.sqrt(np.mean(chunk ** 2))) if chunk.size else 0.0
        self._samples += len(chunk)
        if rms >= self._threshold:
            self._silence = 0
            if not self._open:
                self._open = True
                events.append(('start', self._samples))
        elif self._open:
            self._silence += 1
            if self._silence >= self._end_silence or is_final:
                self._open = False
                self._silence = 0
                events.append(('end', self._samples))
        elif is_final and self._open:
            self._open = False
            events.append(('end', self._samples))
        return events


class _TrackVadState:
    def __init__(self, config: AudioTrackConfig, vad: Any) -> None:
        self.config = config
        self.vad = vad
        self.chunk_samples = int(getattr(vad, 'chunk_samples', 1600))
        self.pending = np.zeros(0, dtype=np.float32)
        self.pre_speech: list[np.ndarray] = []
        self.speech_chunks: list[np.ndarray] = []
        self.segment_snrs: list[float] = []
        self.segment_peak = 0.0
        self.speaking = False
        self.last_ts = 0.0
        self.buffer: deque[tuple[np.ndarray, float, bool, float]] = deque(maxlen=100)


class MultiTrackAudioHub:
    """Open N-track audio ingestion, per-track streaming VAD, and cross-track bleed arbitration."""

    def __init__(
        self,
        *,
        registry: TrackAdapterRegistry = DEFAULT_TRACK_ADAPTER_REGISTRY,
        bleed_arbiter: CrossTrackBleedArbiter | None = None,
        vad_factory: Callable[[], Any] | None = None,
        bleed_config_provider: Callable[[], dict] | None = None,
        on_utterance: Callable[[TrackUtterance], None] | None = None,
        on_live_chunk: Callable[[AudioTrackConfig, np.ndarray, bool, list[np.ndarray]], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        max_duration_s: float = 8.0,
        adapter_kwargs: dict[str, dict[str, Any]] | None = None,
        peer_active_provider: Callable[[], bool] | None = None,
        turn_taking_provider: Callable[[], bool] | None = None,
    ) -> None:
        self._registry = registry
        self._arbiter = bleed_arbiter or CrossTrackBleedArbiter()
        self._vad_factory = vad_factory
        self._bleed_config_provider = bleed_config_provider or (
            lambda: {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0}
        )
        self._on_utterance = on_utterance
        self._on_live_chunk = on_live_chunk
        self._on_log = on_log or (lambda msg: None)
        self._max_duration_s = max_duration_s
        self._adapter_kwargs = adapter_kwargs or {}
        self._peer_active_provider = peer_active_provider or (lambda: False)
        self._turn_taking_provider = turn_taking_provider or (lambda: False)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._frame_event = threading.Event()
        self._adapters: dict[str, TrackAdapter] = {}
        self._states: dict[str, _TrackVadState] = {}
        self._metrics: dict[str, dict[str, Any]] = {}
        self._vad_thread: threading.Thread | None = None

    def _create_vad(self) -> Any:
        if self._vad_factory is not None:
            return self._vad_factory()
        try:
            from app.vad_fsmn import FsmnVadStream
            if FsmnVadStream.available():
                stream = FsmnVadStream()
                stream.load()
                return stream
        except Exception:
            pass
        return _EnergyFallbackVad()

    def start(self, tracks: list[AudioTrackConfig]) -> tuple[bool, str]:
        self.stop()
        enabled = [t for t in tracks if t.enabled]
        if not enabled:
            return False, 'no enabled audio tracks'
        self._stop_event.clear()
        self._frame_event.clear()
        for track in enabled:
            self._arbiter.remove_track(track.track_id)

        by_adapter: dict[str, list[AudioTrackConfig]] = {}
        with self._lock:
            self._states = {}
            self._metrics = {}
            self._adapters = {}
            for track in enabled:
                self._states[track.track_id] = _TrackVadState(track, self._create_vad())
                self._metrics[track.track_id] = {
                    'noise_floor_rms': 1e-5,
                    'snr_db': 0.0,
                    'utterances_count': 0,
                    'bleed_suppressed_count': 0,
                }
                by_adapter.setdefault(track.adapter, []).append(track)

        started_any = False
        errors = []
        for adapter_name, adapter_tracks in by_adapter.items():
            adapter = None
            try:
                adapter = self._registry.create(adapter_name, **self._adapter_kwargs.get(adapter_name, {}))
                adapter.start(adapter_tracks, self._on_frame, self._on_status)
                with self._lock:
                    self._adapters[adapter_name] = adapter
                started_any = True
            except Exception as exc:
                if adapter is not None:
                    try:
                        adapter.stop()
                    except Exception:
                        pass
                errors.append(f'{adapter_name}: {exc}')
                self._on_log(f'[多轨] 适配器 {adapter_name} 启动失败: {exc}')

        if not started_any:
            self.stop()
            return False, '; '.join(errors) or 'no audio adapter started'

        self._vad_thread = threading.Thread(target=self._vad_loop, daemon=True, name='multi-track-vad')
        self._vad_thread.start()
        return True, f'started {len(enabled)} track(s)'

    def stop(self) -> None:
        self._stop_event.set()
        self._frame_event.set()
        with self._lock:
            adapters = list(self._adapters.values())
            self._adapters.clear()
        for adapter in adapters:
            try:
                adapter.stop()
            except Exception:
                pass
        if self._vad_thread is not None:
            self._vad_thread.join(timeout=10)
            self._vad_thread = None
        with self._lock:
            self._states.clear()

    def _on_status(self, snapshot: dict) -> None:
        return None

    def _on_frame(self, track_id: str, pcm_16k: np.ndarray, raw_peak: float,
                  clipping: bool, ts_mono: float) -> None:
        if self._stop_event.is_set() or not pcm_16k.size:
            return
        with self._lock:
            state = self._states.get(track_id)
            if state is None:
                return
            state.buffer.append((pcm_16k, raw_peak, clipping, ts_mono))
        self._frame_event.set()

    def _emit_segment(self, state: _TrackVadState, total: np.ndarray, snrs: list[float],
                      peak: float, ended_at: float) -> None:
        duration_s = len(total) / 16000.0
        started_at = max(0.0, ended_at - duration_s)
        rms = float(np.sqrt(np.mean(total ** 2))) if total.size else 0.0
        seg_snr = float(np.percentile(snrs, 75)) if snrs else 0.0

        try:
            bleed_cfg = self._bleed_config_provider() or {}
        except Exception:
            bleed_cfg = {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0}
        bleed_enabled = bool(bleed_cfg.get('enabled', True))
        bleed_window_ms = int(bleed_cfg.get('window_ms', 200))
        if bleed_enabled and bleed_window_ms > 0 and self._peer_active_provider() and not self._stop_event.is_set():
            self._stop_event.wait(min(bleed_window_ms, 200) / 1000.0)
        turn_taking = self._turn_taking_provider()
        compare_from = started_at
        if turn_taking and snrs:
            # Frame timestamps mark chunk ends. Exclude pre-roll from the vote,
            # but keep it in the waveform for recognition.
            compare_from = max(started_at, ended_at - (len(snrs) - 0.5) * state.chunk_samples / 16000)
        suppressed, winner, margin = self._arbiter.should_suppress(
            state.config.track_id, compare_from, ended_at, seg_snr,
            enabled=bleed_enabled,
            window_ms=bleed_window_ms,
            snr_margin_db=float(bleed_cfg.get('snr_margin_db', 6.0)),
            turn_taking=turn_taking,
        )
        if suppressed:
            with self._lock:
                if state.config.track_id in self._metrics:
                    self._metrics[state.config.track_id]['bleed_suppressed_count'] += 1
            self._on_log(
                f"[防串音] 抑制轨 {state.config.track_id} (SNR {seg_snr:.1f}dB, "
                f"低于主轨 {winner} {margin:.1f}dB)"
            )
            return

        with self._lock:
            if state.config.track_id in self._metrics:
                self._metrics[state.config.track_id]['utterances_count'] += 1
        if self._on_utterance is not None:
            from uuid import uuid4
            utterance = TrackUtterance(
                audio=total,
                track_id=state.config.track_id,
                adapter=state.config.adapter,
                candidate_users=state.config.candidate_users,
                verify_voiceprint=state.config.verify_voiceprint,
                started_at=started_at,
                ended_at=ended_at,
                rms=rms,
                peak=peak,
                snr_db=seg_snr,
                audio_id=uuid4().hex,
            )
            self._on_utterance(utterance)

    def _pop_segment(self, state: _TrackVadState, ended_at: float):
        if not state.speech_chunks:
            state.speaking = False
            state.segment_snrs.clear()
            state.segment_peak = 0.0
            return None
        total = np.concatenate(state.speech_chunks)
        snrs = list(state.segment_snrs)
        peak = state.segment_peak
        state.speech_chunks.clear()
        state.segment_snrs.clear()
        state.segment_peak = 0.0
        state.speaking = False
        return (state, total, snrs, peak, ended_at)

    def _process_track_chunks(self, state: _TrackVadState) -> tuple[bool, list[tuple]]:
        with self._lock:
            if not state.buffer:
                return False, []
            items = list(state.buffer)
            state.buffer.clear()
        pcm = np.concatenate([x[0] for x in items])
        max_peak = max((x[1] for x in items), default=0.0)
        last_ts = items[-1][3]
        state.last_ts = last_ts
        state.pending = np.concatenate([state.pending, pcm])
        chunk_samples = state.chunk_samples
        max_samples = int(self._max_duration_s * 16000)
        completed: list[tuple] = []

        while len(state.pending) >= chunk_samples:
            chunk = state.pending[:chunk_samples]
            state.pending = state.pending[chunk_samples:]
            chunk_ts = max(0.0, last_ts - len(state.pending) / 16000.0)
            rms = float(np.sqrt(np.mean(chunk ** 2))) if chunk.size else 0.0
            noise_floor, snr_db = self._arbiter.record_frame(
                state.config.track_id, chunk_ts, rms, state.speaking
            )
            with self._lock:
                m = self._metrics.get(state.config.track_id)
                if m is not None:
                    m['noise_floor_rms'] = noise_floor
                    m['snr_db'] = round(snr_db, 1)

            if state.speaking:
                state.speech_chunks.append(chunk)
                state.segment_snrs.append(snr_db)
                state.segment_peak = max(state.segment_peak, max_peak)
            else:
                state.pre_speech.append(chunk)
                if len(state.pre_speech) > 20:
                    state.pre_speech.pop(0)

            try:
                events = state.vad.feed(chunk)
            except Exception as exc:
                self._on_log(f"[多轨] 轨 {state.config.track_id} VAD 异常, 切换能量断句: {exc}")
                state.vad = _EnergyFallbackVad()
                events = state.vad.feed(chunk)

            if self._on_live_chunk is not None:
                try:
                    self._on_live_chunk(state.config, chunk, state.speaking, state.speech_chunks)
                except Exception:
                    pass

            for kind, _offset in events:
                if kind == 'start' and not state.speaking:
                    state.speaking = True
                    state.speech_chunks = list(state.pre_speech)
                    state.pre_speech.clear()
                    state.segment_snrs = [snr_db]
                    state.segment_peak = max_peak
                elif kind == 'end' and state.speaking:
                    seg = self._pop_segment(state, chunk_ts)
                    if seg is not None:
                        completed.append(seg)

            if state.speaking and sum(len(c) for c in state.speech_chunks) >= max_samples:
                seg = self._pop_segment(state, chunk_ts)
                if seg is not None:
                    completed.append(seg)
                if hasattr(state.vad, 'reset'):
                    state.vad.reset()
        return True, completed

    def _emit_completed(self, completed):
        if len(completed) > 1 and self._turn_taking_provider():
            completed.sort(key=lambda segment: segment[-1])
        for item in completed:
            self._emit_segment(*item)

    def _vad_loop(self) -> None:
        while not self._stop_event.is_set():
            self._frame_event.wait(timeout=0.03)
            self._frame_event.clear()
            with self._lock:
                states = list(self._states.values())
            completed = []
            # Drain all tracks to quiescence before evaluating cross-track bleed so no
            # track flushes while a concurrent louder track's frames sit unread in its buffer.
            for _ in range(16):
                progressed = False
                for state in states:
                    got, segs = self._process_track_chunks(state)
                    if got:
                        progressed = True
                    if segs:
                        completed.extend(segs)
                if not progressed:
                    break
            self._emit_completed(completed)
        # Flush trailing speech segments on clean stop.
        with self._lock:
            states = list(self._states.values())
        completed = []
        for state in states:
            _, segs = self._process_track_chunks(state)
            completed.extend(segs)
            if state.speaking and state.speech_chunks:
                seg = self._pop_segment(state, state.last_ts or time.monotonic())
                if seg is not None:
                    completed.append(seg)
        self._emit_completed(completed)

    def get_statuses(self) -> list[dict]:
        with self._lock:
            adapters = list(self._adapters.values())
            metrics = {tid: dict(m) for tid, m in self._metrics.items()}
        statuses = []
        for adapter in adapters:
            for item in adapter.list_statuses():
                tid = item.get('track_id')
                if tid in metrics:
                    item = {**item, **metrics[tid]}
                statuses.append(item)
        statuses.sort(key=lambda s: s.get('track_id', ''))
        return statuses

    def get_aggregate_volume(self) -> int:
        return max((int(s.get('level', 0)) for s in self.get_statuses() if s.get('status') == 'running'), default=0)

