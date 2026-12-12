"""Unit tests for Slice M1: open multi-track audio kernel, bleed arbiter, scoped voiceprint, and pinned tracker."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

import numpy as np
import torch

from app import storage
from app.audio_tracks import (
    AudioTrackConfig,
    BrowserTrackAdapter,
    CrossTrackBleedArbiter,
    MultiTrackAudioHub,
    DEFAULT_TRACK_ADAPTER_REGISTRY,
    SoundDeviceTrackAdapter,
    TrackAdapter,
    TrackAdapterRegistry,
    extract_channel,
    required_channel_count,
    resample_to_16k,
)
from app.control.speaker_tracker import EvidenceSource, IdentityEvidence, SpeakerStatus, SpeakerTracker
from app.managers.voiceprint_manager import VoiceprintManager


class AudioTrackStorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:', check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.db = patch.object(storage, '_get_conn', return_value=self.conn)
        self.db.start()
        storage.init_db()

    def tearDown(self):
        self.db.stop()
        self.conn.close()

    def test_track_crud_and_routing_modes(self):
        self.assertEqual(storage.list_audio_tracks(), [])
        t1 = storage.upsert_audio_track(
            'track_mailada', label='麦拉达', adapter='sounddevice',
            device_name='麦克风 (USB Audio & HID)', hostapi='Windows WASAPI',
            channel_mode='left', gain=1.2, candidate_users=['alice', 'bob'],
            verify_voiceprint=False, enabled=True,
        )
        t2 = storage.upsert_audio_track(
            'track_pin', label='领夹1', channel_mode='ch:2',
            candidate_users=['charlie'], verify_voiceprint=False, enabled=True,
        )
        self.assertEqual(t1['candidate_users'], ['alice', 'bob'])
        self.assertEqual(AudioTrackConfig.from_dict(t1).routing_mode, 'scoped_group')
        self.assertEqual(AudioTrackConfig.from_dict(t2).routing_mode, 'pinned_direct')
        t2v = storage.upsert_audio_track(
            'track_pin', label='领夹1', channel_mode='ch:2',
            candidate_users=['charlie'], verify_voiceprint=True, enabled=True,
        )
        self.assertEqual(AudioTrackConfig.from_dict(t2v).routing_mode, 'pinned_verify')
        t3 = storage.upsert_audio_track('track_open', label='开放麦', candidate_users=[])
        self.assertEqual(AudioTrackConfig.from_dict(t3).routing_mode, 'open')
        self.assertEqual([t['track_id'] for t in storage.list_audio_tracks()], ['track_mailada', 'track_open', 'track_pin'])
        self.assertTrue(storage.delete_audio_track('track_open'))
        self.assertFalse(storage.delete_audio_track('track_open'))
        self.assertIsNone(storage.get_audio_track('track_open'))

    def test_validation_rejects_bad_inputs(self):
        bad_cases = [
            dict(track_id='../bad', label='x'),
            dict(track_id='ok', label='   '),
            dict(track_id='ok', label='x', channel_mode='ch:32'),
            dict(track_id='ok', label='x', channel_mode='stereo'),
            dict(track_id='ok', label='x', gain=0.01),
            dict(track_id='ok', label='x', gain=True),
            dict(track_id='ok', label='x', candidate_users=['../evil']),
            dict(track_id='ok', label='x', candidate_users=['alice', 'alice']),
            dict(track_id='ok', label='x', verify_voiceprint=1),
            dict(track_id='ok', label='x', enabled='yes'),
            dict(track_id='ok', label='x', device_index=-1),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    storage.upsert_audio_track(**kwargs)

    def test_bleed_config_persistence_and_validation(self):
        self.assertEqual(storage.get_multi_track_bleed_config(), {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0})
        updated = storage.set_multi_track_bleed_config(enabled=False, window_ms=350, snr_margin_db=8.5)
        self.assertEqual(updated, {'enabled': False, 'window_ms': 350, 'snr_margin_db': 8.5})
        self.assertEqual(storage.get_multi_track_bleed_config(), updated)
        for bad in (
            dict(enabled=1, window_ms=200, snr_margin_db=6.0),
            dict(enabled=True, window_ms=-1, snr_margin_db=6.0),
            dict(enabled=True, window_ms=2001, snr_margin_db=6.0),
            dict(enabled=True, window_ms=200, snr_margin_db=35.0),
        ):
            with self.assertRaises(ValueError):
                storage.set_multi_track_bleed_config(**bad)


    @patch('app.storage.os.listdir', return_value=[])
    @patch('app.storage.glob.glob', return_value=[])
    def test_rename_and_delete_user_sync_audio_tracks_safely(self, _glob, _listdir):
        storage.add_user('alice')
        storage.add_user('bob')
        storage.upsert_audio_track('t_pin', label='Pin', candidate_users=['alice'], verify_voiceprint=False, enabled=True)
        storage.upsert_audio_track('t_grp', label='Grp', candidate_users=['alice', 'bob'], verify_voiceprint=False, enabled=True)
        ok, _ = storage.rename_user('alice', 'alice2')
        self.assertTrue(ok)
        self.assertEqual(storage.get_audio_track('t_pin')['candidate_users'], ['alice2'])
        self.assertEqual(storage.get_audio_track('t_grp')['candidate_users'], ['alice2', 'bob'])
        # Deleting alice2 disables t_pin (fail-closed) and forces verify_voiceprint=True on shrunk t_grp!
        ok, _ = storage.delete_user('alice2')
        self.assertTrue(ok)
        t_pin = storage.get_audio_track('t_pin')
        self.assertEqual(t_pin['candidate_users'], [])
        self.assertFalse(t_pin['enabled'])
        t_grp = storage.get_audio_track('t_grp')
        self.assertEqual(t_grp['candidate_users'], ['bob'])
        self.assertTrue(t_grp['verify_voiceprint'])
        self.assertTrue(t_grp['enabled'])


class ChannelAndResampleTests(unittest.TestCase):
    def test_extract_channel_and_clipping(self):
        stereo = np.array([[0.2, 0.8], [0.4, 0.99]], dtype=np.float32)
        left, peak_l, clip_l = extract_channel(stereo, 'left', gain=1.0)
        right, peak_r, clip_r = extract_channel(stereo, 'right', gain=0.5)
        mono, _, _ = extract_channel(stereo, 'mono', gain=1.0)
        np.testing.assert_allclose(left, [0.2, 0.4], atol=1e-6)
        self.assertFalse(clip_l)
        self.assertAlmostEqual(peak_l, 0.4, places=5)
        np.testing.assert_allclose(right, [0.4, 0.495], atol=1e-6)
        self.assertTrue(clip_r)
        self.assertAlmostEqual(peak_r, 0.99, places=5)
        np.testing.assert_allclose(mono, [0.5, 0.695], atol=1e-6)

        quad = np.array([[0.1, 0.2, 0.3, 0.4]], dtype=np.float32)
        ch2, _, _ = extract_channel(quad, 'ch:2', gain=2.0)
        np.testing.assert_allclose(ch2, [0.6], atol=1e-6)
        with self.assertRaises(ValueError):
            extract_channel(stereo, 'ch:2')
        self.assertEqual(required_channel_count('right'), 2)
        self.assertEqual(required_channel_count('ch:3'), 4)

    def test_resample_to_16k(self):
        x48 = np.linspace(-0.5, 0.5, 4800, dtype=np.float32)
        y16 = resample_to_16k(x48, 48000, 16000)
        self.assertEqual(len(y16), 1600)
        self.assertEqual(y16.dtype, np.float32)
        x44 = np.zeros(4410, dtype=np.float32)
        self.assertEqual(len(resample_to_16k(x44, 44100, 16000)), 1600)
        x16 = np.ones(320, dtype=np.float32)
        np.testing.assert_array_equal(resample_to_16k(x16, 16000, 16000), x16)


class CrossTrackBleedArbiterTests(unittest.TestCase):
    def test_four_turns_keep_primary_and_reject_copies(self):
        arb = CrossTrackBleedArbiter()
        tracks = 'abcd'
        for track in tracks:
            for i in range(10):
                arb.record_frame(track, 1 + i / 10, .001, False)
        for turn, speaker in enumerate(tracks):
            start = 2 + turn * .5
            for i in range(5):
                for index, track in enumerate(tracks):
                    arb.record_frame(track, start + .06 + i / 10 + index * .01,
                                     .2 if track == speaker else .025, True)
            for track in tracks:
                result = arb.should_suppress(track, start, start + .5, 28, turn_taking=True)
                self.assertEqual(result[:2], (False, None) if track == speaker else (True, speaker))
                self.assertFalse(arb.should_suppress(track, start, start + .5, 28,
                                                     enabled=False, turn_taking=True)[0])

    def test_quiet_handoff_excludes_pre_roll_and_one_tail_frame(self):
        arb = CrossTrackBleedArbiter()
        for track in ('previous', 'next'):
            for i in range(10):
                arb.record_frame(track, 1 + i / 10, .001, False)
        for i in range(10):
            arb.record_frame('next', 2.1 + i / 10, .025, True)
            if i < 7:
                arb.record_frame('previous', 2.1 + i / 10, .2, True)
        self.assertTrue(arb.should_suppress('next', 2, 3, 28, turn_taking=True)[0])
        receive = Mock()
        hub = MultiTrackAudioHub(bleed_arbiter=arb, turn_taking_provider=lambda: True,
                                 on_utterance=receive)
        state = Mock(chunk_samples=1600)
        state.config.track_id = 'next'
        hub._emit_segment(state, np.zeros(16000), [28] * 4, .025, 3)
        receive.assert_called_once()
        self.assertEqual(receive.call_args.args[0].started_at, 2)

    def test_batch_order_follows_end_time_only_during_presentation(self):
        active = Mock(return_value=True)
        hub = MultiTrackAudioHub(turn_taking_provider=active)
        hub._emit_segment = Mock()
        batch = [('a', 3), ('b', 2), ('c', 2)]
        hub._emit_completed(batch.copy())
        active.return_value = False
        hub._emit_completed(batch.copy())
        self.assertEqual([c.args[0] for c in hub._emit_segment.call_args_list], list('bcaabc'))

    def test_snr_beats_raw_gain_mismatch(self):
        arb = CrossTrackBleedArbiter()
        # Track A: quiet preamp (noise floor 0.002), strong speaker (0.04 -> ~26 dB SNR)
        # Track B: loud preamp (noise floor 0.05), weak bleed from A (0.10 -> ~6 dB SNR)
        for i in range(10):
            t = 1.0 + i * 0.1
            arb.record_frame('quiet_mic', t, 0.002, speaking=False)
            arb.record_frame('hot_mic', t, 0.05, speaking=False)
        _, snr_a = arb.record_frame('quiet_mic', 2.1, 0.04, speaking=True)
        _, snr_b = arb.record_frame('hot_mic', 2.1, 0.10, speaking=True)
        # Hot mic has higher raw RMS (0.10 > 0.04) but much lower SNR (~6 dB vs ~26 dB) -> suppressed!
        suppressed, winner, margin = arb.should_suppress('hot_mic', 2.0, 2.2, snr_b)
        self.assertTrue(suppressed)
        self.assertEqual(winner, 'quiet_mic')
        self.assertGreater(margin, 10.0)
        # Quiet primary mic is NOT suppressed by hot mic
        suppressed_a, _, _ = arb.should_suppress('quiet_mic', 2.0, 2.2, snr_a)
        self.assertFalse(suppressed_a)

    def test_simultaneous_equal_speakers_and_disabled_mode(self):
        arb = CrossTrackBleedArbiter()
        for i in range(5):
            arb.record_frame('t1', 1.0 + i * 0.1, 0.005, speaking=False)
            arb.record_frame('t2', 1.0 + i * 0.1, 0.005, speaking=False)
        _, s1 = arb.record_frame('t1', 2.0, 0.08, speaking=True)
        _, s2 = arb.record_frame('t2', 2.0, 0.07, speaking=True)
        self.assertFalse(arb.should_suppress('t2', 1.9, 2.1, s2, snr_margin_db=6.0)[0])
        self.assertFalse(arb.should_suppress('t2', 1.9, 2.1, 0.0, enabled=False)[0])

    def test_persistent_fan_noise_adapts_and_distinct_strong_speakers_preserved(self):
        arb = CrossTrackBleedArbiter()
        # Start near-silent then steady fan turns on at 0.02 (> 2.5x initial floor)
        for i in range(5):
            arb.record_frame('fan_mic', 1.0 + i * 0.1, 0.001, speaking=False)
        snr = 99.0
        for i in range(45):
            _, snr = arb.record_frame('fan_mic', 2.0 + i * 0.1, 0.02, speaking=False)
        self.assertLess(snr, 6.0)

        # Two strong distinct speakers (A ~38 dB, B ~22 dB) with uncorrelated RMS envelopes
        arb2 = CrossTrackBleedArbiter()
        for i in range(5):
            arb2.record_frame('sp_a', 1.0 + i * 0.1, 0.002, speaking=False)
            arb2.record_frame('sp_b', 1.0 + i * 0.1, 0.002, speaking=False)
        env_a = [0.20, 0.05, 0.22, 0.04, 0.25, 0.06]
        env_b = [0.02, 0.04, 0.015, 0.045, 0.018, 0.05]  # anti-correlated distinct syllables
        snrs_b = []
        for i, (ra, rb) in enumerate(zip(env_a, env_b)):
            t = 2.0 + i * 0.1
            arb2.record_frame('sp_a', t, ra, speaking=True)
            _, sb = arb2.record_frame('sp_b', t, rb, speaking=True)
            snrs_b.append(sb)
        seg_snr_b = float(np.percentile(snrs_b, 75))
        self.assertGreaterEqual(seg_snr_b, 18.0)
        suppressed, _, _ = arb2.should_suppress('sp_b', 2.0, 2.5, seg_snr_b)
        self.assertFalse(suppressed)


class AdapterAndRegistryTests(unittest.TestCase):
    def test_sounddevice_shared_device_and_fault_isolation(self):
        created_streams = []

        class FakeStream:
            def __init__(self, *, device, samplerate, channels, dtype, callback):
                self.device = device
                self.samplerate = samplerate
                self.channels = channels
                self.callback = callback
                self.active = False
                self.closed = False
                created_streams.append(self)

            def start(self):
                if self.device == 2:
                    raise RuntimeError('usb unplugged')
                self.active = True

            def stop(self):
                self.active = False

            def close(self):
                self.closed = True

        class FakeSD:
            default = type('D', (), {'device': (0, 0)})()
            InputStream = FakeStream

            @staticmethod
            def query_devices():
                return [
                    {'name': 'Mailada USB', 'hostapi': 0, 'max_input_channels': 2, 'default_samplerate': 48000},
                    {'name': 'USB2 Mono', 'hostapi': 0, 'max_input_channels': 1, 'default_samplerate': 48000},
                    {'name': 'Broken USB', 'hostapi': 0, 'max_input_channels': 1, 'default_samplerate': 48000},
                ]

            @staticmethod
            def query_hostapis(idx):
                return {'name': 'Windows WASAPI'}

        frames = []
        adapter = SoundDeviceTrackAdapter(sd_module=FakeSD)
        tracks = [
            AudioTrackConfig('t_left', 'Left', device_name='Mailada USB', channel_mode='left'),
            AudioTrackConfig('t_right', 'Right', device_name='Mailada USB', channel_mode='right'),
            AudioTrackConfig('t_usb2', 'USB2', device_name='USB2 Mono', channel_mode='mono'),
            AudioTrackConfig('t_bad', 'Broken', device_name='Broken USB', channel_mode='mono'),
        ]
        try:
            adapter.start(tracks, lambda tid, pcm, pk, cl, ts: frames.append((tid, pcm, pk, cl)), lambda s: None)
            # Shared Mailada device must open ONLY ONE stream with channels=2
            mailada_streams = [s for s in created_streams if s.device == 0]
            self.assertEqual(len(mailada_streams), 1)
            self.assertEqual(mailada_streams[0].channels, 2)
            # Push stereo frame to Mailada stream -> fanned out to t_left and t_right
            indata = np.zeros((480, 2), dtype=np.float32)
            indata[:, 0] = 0.25
            indata[:, 1] = 0.50
            mailada_streams[0].callback(indata, 480, None, None)
            by_track = {tid: pcm for tid, pcm, _, _ in frames}
            self.assertEqual(set(by_track), {'t_left', 't_right'})
            self.assertEqual(len(by_track['t_left']), 160)
            self.assertAlmostEqual(float(np.mean(by_track['t_left'])), 0.25, places=2)
            self.assertAlmostEqual(float(np.mean(by_track['t_right'])), 0.50, places=2)
            # Broken USB failed without affecting healthy streams
            statuses = {s['track_id']: s for s in adapter.list_statuses()}
            self.assertEqual(statuses['t_left']['status'], 'running')
            self.assertEqual(statuses['t_right']['status'], 'running')
            self.assertEqual(statuses['t_usb2']['status'], 'running')
            self.assertEqual(statuses['t_bad']['status'], 'error')
        finally:
            adapter.stop()

    def test_open_registry_and_browser_adapter(self):
        self.assertIn('sounddevice', DEFAULT_TRACK_ADAPTER_REGISTRY.available_adapters())
        self.assertIn('browser', DEFAULT_TRACK_ADAPTER_REGISTRY.available_adapters())

        class CustomNetworkAdapter(TrackAdapter):
            adapter_name = 'network_ws'
            def start(self, tracks, on_frame, on_status): pass
            def stop(self): pass
            def list_statuses(self): return []

        reg = TrackAdapterRegistry()
        reg.register('network_ws', CustomNetworkAdapter)
        self.assertEqual(reg.available_adapters(), ['network_ws'])
        self.assertIsInstance(reg.create('network_ws'), CustomNetworkAdapter)

        received = []
        browser = BrowserTrackAdapter()
        browser.start([], lambda tid, pcm, pk, cl, ts: received.append((tid, len(pcm))), lambda s: None)
        browser.push_utterance(np.zeros(1600, dtype=np.float32), samplerate=16000)
        self.assertEqual(received, [('browser_default', 1600)])
        browser.stop()


class ScopedVoiceprintAndPinnedTrackerTests(unittest.TestCase):
    def test_identify_speaker_scoped_candidates(self):
        from app.managers import voiceprint_manager as vpm
        vpm._init_imports()
        vp = VoiceprintManager.__new__(VoiceprintManager)
        vp._user_manager = Mock()
        vp._user_manager.get_users.return_value = ['alice', 'bob', 'charlie']
        embeddings = {
            'alice': (torch.tensor([[1.0, 0.0, 0.0]]), [None]),
            'bob': (torch.tensor([[0.8, 0.6, 0.0]]), [None]),
            'charlie': (torch.tensor([[0.0, 0.0, 1.0]]), [None]),
        }
        vp._get_cached_voiceprint = lambda u: embeddings.get(u)
        query = torch.tensor([0.99, 0.14, 0.0])
        # Global picks alice
        user_all, _, scores_all = vp.identify_speaker(query, threshold=0.5, return_scores=True)
        self.assertEqual(user_all, 'alice')
        self.assertEqual(set(scores_all), {'alice', 'bob', 'charlie'})
        # Scoped to ['bob', 'charlie'] physically excludes alice
        user_grp, _, scores_grp = vp.identify_speaker(
            query, threshold=0.5, return_scores=True, candidate_users=['bob', 'charlie']
        )
        self.assertEqual(user_grp, 'bob')
        self.assertEqual(set(scores_grp), {'bob', 'charlie'})

    def test_pinned_track_opt_in_and_hold_window(self):
        now = [10.0]
        default_tracker = SpeakerTracker(clock=lambda: now[0])
        ev = IdentityEvidence('a1', 9.0, 10.0, 'alice', 1.0, 0.0, 1.0, 'track_pinned:t1',
                              EvidenceSource.TRACK_PINNED, track_id='t1')
        res = default_tracker.ingest(ev)
        self.assertFalse(res.accepted_for_tracking)
        self.assertEqual(res.reason, 'non_voiceprint_source_rejected')

        pinned_tracker = SpeakerTracker(allow_pinned_track=True, pinned_confirm_hits=1,
                                        hold_s=3.0, clock=lambda: now[0])
        res1 = pinned_tracker.ingest(ev)
        self.assertTrue(res1.switched)
        self.assertEqual(res1.current_speaker, 'alice')
        self.assertEqual(res1.status, SpeakerStatus.CONFIRMED)
        # Hold window still blocks immediate switch to bob
        now[0] = 11.0
        ev2 = IdentityEvidence('a2', 10.1, 11.0, 'bob', 1.0, 0.0, 1.0, 'track_pinned:t2',
                               EvidenceSource.TRACK_PINNED, track_id='t2')
        res2 = pinned_tracker.ingest(ev2)
        self.assertFalse(res2.switched)
        self.assertEqual(res2.reason, 'hold_window_active')
        # Non-voiceprint non-pinned sources STILL rejected
        now[0] = 15.0
        ev_bad = IdentityEvidence('a3', 14.0, 15.0, 'bob', 1.0, 0.0, 1.0, 'rescue',
                                  EvidenceSource.TEXT_RESCUE)
        self.assertEqual(pinned_tracker.ingest(ev_bad).reason, 'non_voiceprint_source_rejected')


class MultiTrackHubAndPipelineTests(unittest.TestCase):
    def test_hub_bleed_suppression_end_to_end(self):
        import time as _time
        from app.audio_tracks import MultiTrackAudioHub, _EnergyFallbackVad

        class PushAdapter(TrackAdapter):
            adapter_name = 'push_test'
            instance = None

            def start(self, tracks, on_frame, on_status):
                PushAdapter.instance = self
                self._tracks = tracks
                self._on_frame = on_frame

            def push(self, track_id, pcm, peak=0.1, ts=None):
                self._on_frame(track_id, pcm, peak, peak >= 0.98, _time.monotonic() if ts is None else ts)

            def stop(self):
                pass

            def list_statuses(self):
                return [{'track_id': t.track_id, 'label': t.label, 'adapter': self.adapter_name,
                         'routing_mode': t.routing_mode, 'status': 'running', 'level': 10,
                         'peak': 0.1, 'clipping': False, 'last_error': ''} for t in self._tracks]

        reg = TrackAdapterRegistry()
        reg.register('push_test', PushAdapter)
        utterances = []
        hub = MultiTrackAudioHub(
            registry=reg,
            vad_factory=_EnergyFallbackVad,
            on_utterance=lambda u: utterances.append(u),
            bleed_config_provider=lambda: {'enabled': True, 'window_ms': 300, 'snr_margin_db': 6.0},
        )
        tracks = [
            AudioTrackConfig('mic_a', 'Mic A', adapter='push_test', candidate_users=('alice',)),
            AudioTrackConfig('mic_b', 'Mic B', adapter='push_test', candidate_users=('bob',)),
        ]
        ok, _ = hub.start(tracks)
        self.assertTrue(ok)
        try:
            t0 = 100.0
            # Quiet baseline frames so adaptive noise floors settle cleanly
            for i in range(6):
                PushAdapter.instance.push('mic_a', np.full(1600, 0.002, dtype=np.float32), peak=0.002, ts=t0 + i * 0.1)
                PushAdapter.instance.push('mic_b', np.full(1600, 0.005, dtype=np.float32), peak=0.005, ts=t0 + i * 0.1)
            # Mic A speaks loudly (0.20 -> ~40 dB SNR); Mic B receives weak bleed (0.02 -> ~12 dB SNR)
            for i in range(4):
                ts = t0 + 0.6 + i * 0.1
                PushAdapter.instance.push('mic_a', np.full(1600, 0.20, dtype=np.float32), peak=0.20, ts=ts)
                PushAdapter.instance.push('mic_b', np.full(1600, 0.02, dtype=np.float32), peak=0.02, ts=ts)
            # Trailing silence ends both segments
            for i in range(5):
                ts = t0 + 1.0 + i * 0.1
                PushAdapter.instance.push('mic_a', np.full(1600, 0.002, dtype=np.float32), peak=0.002, ts=ts)
                PushAdapter.instance.push('mic_b', np.full(1600, 0.005, dtype=np.float32), peak=0.005, ts=ts)
            deadline = _time.monotonic() + 3.0
            while _time.monotonic() < deadline:
                statuses = {s['track_id']: s for s in hub.get_statuses()}
                if statuses['mic_a']['utterances_count'] >= 1 and statuses['mic_b']['bleed_suppressed_count'] >= 1:
                    break
                _time.sleep(0.02)
            statuses = {s['track_id']: s for s in hub.get_statuses()}
            self.assertEqual(statuses['mic_a']['utterances_count'], 1)
            self.assertEqual(statuses['mic_b']['utterances_count'], 0)
            self.assertEqual(statuses['mic_b']['bleed_suppressed_count'], 1)
            self.assertEqual([u.track_id for u in utterances], ['mic_a'])
            self.assertEqual(utterances[0].candidate_users, ('alice',))
        finally:
            hub.stop()

    def test_listen_manager_pinned_direct_and_scoped_group(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.managers import listen_manager as lm_mod
        from app.managers.listen_manager import ListenManager
        lm_mod._init_imports()

        m = ListenManager.__new__(ListenManager)
        m._vp_manager = Mock(current_model='eres2netv2')
        m._vp_manager.identify_speaker.return_value = ('bob', 0.78, {'bob': 0.78, 'charlie': 0.30})
        m.similarity_threshold = 0.5
        m._presentation_manager = None
        m._ppt_manager = None
        m._presentation_router = None
        m._ir_manager = None
        m._serial_manager = None
        m._last_speaker = None
        m._speaker_last_ts = 0
        m._speaker_streak = 0
        m._executor = ThreadPoolExecutor(max_workers=2)
        m._asr_job = Mock(return_value=('hello', 5.0))
        m._vp_job = Mock(return_value=(torch.ones(192), 5.0))
        for name in ('log', 'add_transcript', 'add_emit_log'):
            setattr(m, name, Mock())
        for name in ('_rescue_speaker', '_session_smooth_speaker', '_match_user_prompts'):
            setattr(m, name, Mock(return_value=None))

        decisions = []
        now = [10.0]
        tracker = SpeakerTracker(allow_pinned_track=True, pinned_confirm_hits=1, hold_s=1.0, clock=lambda: now[0])
        m.set_speaker_tracker(tracker, on_decision=lambda ev, dec, frozen_fence=None: decisions.append((ev, dec)))
        try:
            # 1) Pinned direct skips _vp_job, confirms via TRACK_PINNED, AND executes normal commands!
            m._ppt_manager = Mock()
            m._ppt_manager.match_ppt_prompt.return_value = (None, None, 0)
            m._presentation_router = Mock(is_remote=False, authority=None)
            m._presentation_router.execute.return_value = (True, 'OK')
            m._asr_job = Mock(return_value=('下一页', 5.0))
            meta_pin = {'audio_id': 'a1', 'started_at': 9.0, 'ended_at': 10.0,
                        'track_id': 'mic_1', 'candidate_users': ['alice'], 'verify_voiceprint': False}
            res_pin = m._dispatch_array_single(np.ones(3200, dtype=np.float32) * 0.2, capture_meta=meta_pin)
            m._vp_job.assert_not_called()
            self.assertEqual(res_pin['status'], 'executed')
            self.assertEqual(res_pin['matched_prompt'], 'next')
            m._presentation_router.execute.assert_called_once()
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0][0].source, EvidenceSource.TRACK_PINNED)
            self.assertEqual(decisions[0][0].track_id, 'mic_1')
            self.assertEqual(decisions[0][1].current_speaker, 'alice')
            self.assertTrue(decisions[0][1].switched)

            # 2) Scoped group calls _vp_job and passes candidate_users=('bob', 'charlie')
            now[0] = 12.0
            m._asr_job = Mock(return_value=('hello', 5.0))
            meta_grp = {'audio_id': 'a2', 'started_at': 11.0, 'ended_at': 12.0,
                        'track_id': 'mic_2', 'candidate_users': ['bob', 'charlie'], 'verify_voiceprint': False}
            m._dispatch_array_single(np.ones(3200, dtype=np.float32) * 0.2, capture_meta=meta_grp)
            m._vp_job.assert_called_once()
            _, kwargs = m._vp_manager.identify_speaker.call_args
            self.assertEqual(kwargs.get('candidate_users'), ('bob', 'charlie'))
            self.assertEqual(decisions[-1][0].source, EvidenceSource.VOICEPRINT)
            self.assertEqual(decisions[-1][0].track_id, 'mic_2')
        finally:
            m._executor.shutdown(wait=True)

    def test_fail_closed_resolution_and_usb_reenumeration_safety(self):
        from app.managers.listen_manager import ListenManager
        conn = sqlite3.connect(':memory:', check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with patch.object(storage, '_get_conn', return_value=conn):
            storage.init_db()
            storage.upsert_audio_track('srv1', label='Srv', adapter='sounddevice', enabled=False)
            storage.upsert_audio_track('br_pin', label='BrPin', adapter='browser', candidate_users=['alice'], enabled=True)
            storage.upsert_audio_track('br_off', label='BrOff', adapter='browser', candidate_users=['bob'], enabled=False)
            m = ListenManager.__new__(ListenManager)
            # All configured server tracks disabled -> returns [] (does NOT fall back to default global mic)
            self.assertEqual(m._resolve_server_tracks(), [])
            # Explicit unknown / disabled / non-browser track_id -> fails closed (None)
            self.assertIsNone(m._resolve_browser_track('nonexistent'))
            self.assertIsNone(m._resolve_browser_track('br_off'))
            self.assertIsNone(m._resolve_browser_track('srv1'))
            self.assertEqual(m._resolve_browser_track('br_pin').track_id, 'br_pin')
        conn.close()

        # USB re-enumeration: if index 0 changes device name before _open, refuse to open wrong mic!
        opened_names = []

        class ReEnumStream:
            def __init__(self, *, device, samplerate, channels, dtype, callback):
                opened_names.append(FakeReEnumSD.devices[device]['name'])
                self.active = True
            def start(self): pass
            def stop(self): self.active = False
            def close(self): pass

        class FakeReEnumSD:
            devices = [{'name': 'Mailada USB', 'hostapi': 0, 'max_input_channels': 2, 'default_samplerate': 48000}]
            default = type('D', (), {'device': (0, 0)})()
            InputStream = ReEnumStream
            @classmethod
            def query_devices(cls): return cls.devices
            @staticmethod
            def query_hostapis(idx): return {'name': 'Windows WASAPI'}

        adapter = SoundDeviceTrackAdapter(sd_module=FakeReEnumSD)
        track = AudioTrackConfig('t_mailada', 'Mailada', device_name='Mailada USB', channel_mode='mono')
        adapter._configure([track], lambda s: None)
        adapter._on_frame = lambda *a: None
        adapter._bind(track)
        # Swap device at index 0 to a DIFFERENT mic before _open
        FakeReEnumSD.devices = [{'name': 'Wrong Bystander Mic', 'hostapi': 0, 'max_input_channels': 2, 'default_samplerate': 48000}]
        adapter._open(0, adapter._groups[0])
        self.assertEqual(opened_names, [])
        self.assertEqual(adapter.list_statuses()[0]['status'], 'reconnecting')
        # USB re-enumeration during start(): mutating _groups inside _open must not raise RuntimeError
        FakeReEnumSD.devices = [{'name': 'Mailada USB', 'hostapi': 0, 'max_input_channels': 2, 'default_samplerate': 48000}]
        adapter2 = SoundDeviceTrackAdapter(sd_module=FakeReEnumSD)
        original_query = FakeReEnumSD.query_devices
        calls = [0]
        def flaky_query():
            calls[0] += 1
            if calls[0] >= 2:
                return [{'name': 'Swapped Mic', 'hostapi': 0, 'max_input_channels': 2, 'default_samplerate': 48000}]
            return original_query()
        try:
            with patch.object(FakeReEnumSD, 'query_devices', side_effect=flaky_query):
                adapter2.start([track], lambda *a: None, lambda s: None)
            self.assertEqual(adapter2.list_statuses()[0]['status'], 'reconnecting')
        finally:
            adapter2.stop()

    @patch('app.storage.os.listdir', return_value=[])
    @patch('app.storage.glob.glob', return_value=[])
    def test_running_hub_refreshes_renamed_and_deleted_pinned_users(self, _glob, _listdir):
        from app.audio_tracks import TrackUtterance
        from app.managers.listen_manager import ListenManager
        conn = sqlite3.connect(':memory:', check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with patch.object(storage, '_get_conn', return_value=conn):
            storage.init_db()
            storage.add_user('alice')
            storage.upsert_audio_track('t_live', label='LivePin', candidate_users=['alice'], verify_voiceprint=False, enabled=True)
            m = ListenManager.__new__(ListenManager)
            m.log = Mock()
            enqueued = []
            m._enqueue_work = lambda kind, payload: enqueued.append((kind, payload))
            # Rename alice -> alice_new while hub still holds stale AudioTrackConfig(candidate_users=('alice',))
            storage.rename_user('alice', 'alice_new')
            utt = TrackUtterance(np.ones(1600, dtype=np.float32) * 0.1, 't_live', 'sounddevice',
                                 ('alice',), False, 1.0, 1.1, 0.1, 0.1, 20.0, 'u1')
            m._on_track_utterance(utt)
            self.assertEqual(len(enqueued), 1)
            self.assertEqual(enqueued[0][1][1]['candidate_users'], ['alice_new'])
            # Delete alice_new -> track disabled -> running hub drops utterance fail-closed!
            storage.delete_user('alice_new')
            m._on_track_utterance(utt)
            self.assertEqual(len(enqueued), 1)
            # Persisted track named 'default_server_mic' MUST still honor DB disable & execution-time recheck!
            storage.add_user('bob')
            storage.upsert_audio_track('default_server_mic', label='DefaultPersisted',
                                       candidate_users=['bob'], verify_voiceprint=False, enabled=True)
            m._vp_manager = Mock()
            m._presentation_manager = None
            m._ppt_manager = Mock()
            m._ppt_manager.match_ppt_prompt.return_value = (None, None, 0)
            m._presentation_router = Mock(is_remote=False, authority=None)
            m._presentation_router.execute.return_value = (True, 'OK')
            m._ir_manager = None
            m._serial_manager = None
            m._speaker_tracker = None
            m._last_speaker = None
            m._speaker_last_ts = 0
            m._speaker_streak = 0
            m.similarity_threshold = 0.5
            for name in ('add_transcript', 'add_emit_log'):
                setattr(m, name, Mock())
            for name in ('_rescue_speaker', '_session_smooth_speaker', '_match_user_prompts'):
                setattr(m, name, Mock(return_value=None))
            # Disable default_server_mic AFTER capture_meta was queued -> execution-time recheck blocks it!
            storage.upsert_audio_track('default_server_mic', label='DefaultPersisted',
                                       candidate_users=['bob'], verify_voiceprint=False, enabled=False)
            queued_meta = {'audio_id': 'q1', 'started_at': 1.0, 'ended_at': 2.0,
                           'track_id': 'default_server_mic', 'adapter': 'sounddevice',
                           'candidate_users': ['bob'], 'verify_voiceprint': False, 'track_persisted': True}
            res = m._identify_and_execute('下一页', None, capture_meta=queued_meta)
            self.assertEqual(res['status'], 'ignored')
            m._presentation_router.execute.assert_not_called()
            # Re-enable with verify_voiceprint=True -> embedding=None must fail closed instead of executing unverified!
            storage.upsert_audio_track('default_server_mic', label='DefaultPersisted',
                                       candidate_users=['bob'], verify_voiceprint=True, enabled=True)
            res2 = m._identify_and_execute('下一页', None, capture_meta=queued_meta)
            self.assertEqual(res2.get('matched_prompt'), None)
            m._presentation_router.execute.assert_not_called()
            # Changing persisted track adapter OR creating a browser track named default_server_mic
            # while a synthesized fallback mic runs must BOTH fail closed!
            storage.upsert_audio_track('default_server_mic', label='HijackBrowser', adapter='browser',
                                       candidate_users=['bob'], verify_voiceprint=False, enabled=True)
            self.assertEqual(m._live_track_policy('default_server_mic', (), False, persisted=False, adapter='sounddevice')[0], False)
            self.assertEqual(m._live_track_policy('default_server_mic', ['bob'], False, persisted=True, adapter='sounddevice')[0], False)
        conn.close()

    def test_audio_track_routes_crud_and_bleed_config(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api import routes

        conn = sqlite3.connect(':memory:', check_same_thread=False)
        conn.row_factory = sqlite3.Row
        app = FastAPI()
        app.include_router(routes.router)
        fake_listen = Mock(server_listening=False, _server_listening=False, _track_adapter_registry=None)
        fake_listen.get_audio_track_statuses.return_value = []
        with patch.object(storage, '_get_conn', return_value=conn), \
                patch.dict(routes._managers, {'listen': fake_listen}):
            storage.init_db()
            with TestClient(app) as client:
                r = client.get('/api/audio_tracks')
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()['tracks'], [])
                self.assertIn('sounddevice', r.json()['available_adapters'])

                payload = {
                    'track_id': 'mailada', 'label': '麦拉达', 'adapter': 'sounddevice',
                    'device_name': '麦克风 (USB Audio & HID)', 'hostapi': 'Windows WASAPI',
                    'channel_mode': 'mono', 'gain': 1.0, 'candidate_users': ['alice', 'bob'],
                    'verify_voiceprint': False, 'enabled': True,
                }
                r_post = client.post('/api/audio_tracks', json=payload)
                self.assertEqual(r_post.status_code, 200)
                self.assertEqual(r_post.json()['track']['candidate_users'], ['alice', 'bob'])

                r_bad = client.post('/api/audio_tracks', json={**payload, 'adapter': 'unknown_adapter'})
                self.assertEqual(r_bad.status_code, 400)

                r_bleed = client.put('/api/audio_tracks/bleed_config',
                                     json={'enabled': True, 'window_ms': 250, 'snr_margin_db': 7.5})
                self.assertEqual(r_bleed.status_code, 200)
                self.assertEqual(r_bleed.json()['bleed_config']['window_ms'], 250)

                r_del = client.delete('/api/audio_tracks/mailada')
                self.assertEqual(r_del.status_code, 200)
                self.assertTrue(r_del.json()['deleted'])
        conn.close()


class PortAudioWorkerTests(unittest.TestCase):
    def test_concurrency_reentrancy_and_exception(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from app.audio_tracks import run_on_portaudio_thread as run
        def nested():
            return run(lambda: (threading.get_ident(), threading.current_thread().name))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: run(nested), range(32)))
        self.assertEqual(len({i for i, _ in results}), 1)
        self.assertEqual({n for _, n in results}, {'portaudio-worker'})
        with self.assertRaisesRegex(ValueError, 'worker failure'):
            run(lambda: (_ for _ in ()).throw(ValueError('worker failure')))
        self.assertEqual(run(lambda: 42), 42)

    def exercise(self, *, other_name=False, short_channels=False, reconnect=False):
        import threading
        import time
        from types import SimpleNamespace
        from app.audio_tracks import list_sounddevice_inputs, run_on_portaudio_thread
        calls, opened, streams = [], [], []
        def record(name):
            calls.append((name, threading.get_ident(), threading.current_thread().name))
        devices = [dict(name='USB Mic', hostapi=0, max_input_channels=2, default_samplerate=48000),
                   dict(name='Other Mic' if other_name else 'USB Mic', hostapi=1,
                        max_input_channels=1 if short_channels else 2, default_samplerate=44100)]
        class Stream:
            def __init__(self, **kwargs):
                record('InputStream')
                self.device = kwargs['device']
                self.running = False
                streams.append(self)
                opened.append(self.device)
            @property
            def active(self):
                record('active')
                return self.running
            def start(self):
                record('start')
                if self.device == 0:
                    raise RuntimeError('PaErrorCode -9999 WdmSyncIoctl')
                self.running = True
            def stop(self):
                record('stop')
                self.running = False
            def close(self):
                record('close')
        class SD:
            default = SimpleNamespace(device=(0, 0))
            InputStream = Stream
            def query_devices(self):
                record('query_devices')
                return devices
            def query_hostapis(self, index=None):
                record('query_hostapis')
                apis = [dict(name='Windows WASAPI'), dict(name='Windows DirectSound')]
                return apis if index is None else apis[index]
            def _terminate(self):
                record('_terminate')
            def _initialize(self):
                record('_initialize')
        sd = SD()
        def load():
            record('load')
            return sd
        adapter = SoundDeviceTrackAdapter()
        with patch('app.audio_tracks._load_sounddevice', side_effect=load):
            try:
                adapter.start([AudioTrackConfig('a', 'mic', device_name='USB Mic',
                    channel_mode='right')], lambda *args: None, lambda *args: None)
                expected = 'error' if other_name or short_channels else 'running'
                self.assertEqual(adapter.list_statuses()[0]['status'], expected)
                if expected == 'running':
                    self.assertEqual(adapter.list_statuses()[0]['samplerate'], 44100)
                    list_sounddevice_inputs(refresh=True)
                    self.assertNotIn('_terminate', [n for n, _, _ in calls])
                    self.assertNotIn('_initialize', [n for n, _, _ in calls])
                    if reconnect:
                        run_on_portaudio_thread(lambda: setattr(streams[-1], 'running', False))
                        deadline = time.monotonic() + 4
                        while len(opened) < 4 and time.monotonic() < deadline:
                            time.sleep(0.02)
                        self.assertGreaterEqual(len(opened), 4)
                else:
                    self.assertEqual(opened, [0])
                    self.assertIn('-9999', adapter.list_statuses()[0]['last_error'])
            finally:
                adapter.stop()
        self.assertEqual(len({i for _, i, _ in calls}), 1)
        self.assertEqual({n for _, _, n in calls}, {'portaudio-worker'})
        self.assertIn('stop', [n for n, _, _ in calls])
        self.assertIn('close', [n for n, _, _ in calls])

    def test_worker_lifecycle_reconnect_fallback_and_refresh_guard(self):
        self.exercise(reconnect=True)

    def test_fallback_never_uses_other_microphone(self):
        self.exercise(other_name=True)

    def test_fallback_skips_insufficient_channels(self):
        self.exercise(short_channels=True)

    def test_capture_sounddevice_ambient_resolves_track_native_rate_and_fallback(self):
        from types import SimpleNamespace
        from app.audio_tracks import capture_sounddevice_ambient

        opened = []

        class Stream:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                opened.append((kwargs['device'], kwargs['samplerate'], kwargs['channels']))
                if kwargs['device'] == 9 and kwargs['samplerate'] == 16000:
                    raise RuntimeError('Invalid sample rate [PaErrorCode -9997]')
                if kwargs['device'] == 9 and kwargs['channels'] == 1:
                    raise RuntimeError('Invalid number of channels [PaErrorCode -9998]')
                if kwargs['device'] == 1:
                    raise RuntimeError('Invalid number of channels [PaErrorCode -9998]')

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n):
                return np.full((n, self.kwargs['channels']), 0.05, dtype=np.float32), False

        class SD:
            default = SimpleNamespace(device=(5, 0))
            InputStream = Stream
            refreshed = 0

            def _terminate(self):
                self.refreshed += 1

            def _initialize(self):
                pass

            def query_devices(self):
                return [
                    dict(name='Mapper In', hostapi=0, max_input_channels=2, default_samplerate=44100),
                    dict(name='Mapper Out', hostapi=0, max_input_channels=0, default_samplerate=44100),
                    dict(name='USB Mic', hostapi=1, max_input_channels=2, default_samplerate=44100),
                    dict(name='Out', hostapi=1, max_input_channels=0, default_samplerate=48000),
                    dict(name='Out2', hostapi=2, max_input_channels=0, default_samplerate=48000),
                    dict(name='USB Mic', hostapi=1, max_input_channels=2, default_samplerate=44100),
                    dict(name='Out3', hostapi=2, max_input_channels=0, default_samplerate=48000),
                    dict(name='Out4', hostapi=2, max_input_channels=0, default_samplerate=48000),
                    dict(name='Out5', hostapi=2, max_input_channels=0, default_samplerate=48000),
                    dict(name='USB Mic', hostapi=2, max_input_channels=2, default_samplerate=48000),
                ]

            def query_hostapis(self):
                return [dict(name='MME'), dict(name='Windows DirectSound'), dict(name='Windows WASAPI')]

        sd = SD()
        track = AudioTrackConfig(
            track_id='mailada', label='麦拉达', device_name='USB Mic',
            device_index=9, hostapi='Windows WASAPI', channel_mode='mono',
        )
        audio, name, api = capture_sounddevice_ambient(
            duration_s=0.1, target_sr=16000, track=track, legacy_device_index=1, sd_module=sd
        )
        self.assertEqual(sd.refreshed, 1)
        self.assertEqual(name, 'USB Mic')
        self.assertEqual(api, 'Windows WASAPI')
        self.assertEqual(len(audio), 1600)
        self.assertIn((9, 48000, 2), opened)

        # Without a track, stale output-only legacy_device_index=1 must fall back to default input device 5.
        audio2, name2, api2 = capture_sounddevice_ambient(
            duration_s=0.1, target_sr=16000, track=None, legacy_device_index=1, sd_module=sd
        )
        self.assertEqual(name2, 'USB Mic')
        self.assertEqual(api2, 'Windows DirectSound')
        self.assertEqual(len(audio2), 1600)


if __name__ == '__main__':
    unittest.main()
