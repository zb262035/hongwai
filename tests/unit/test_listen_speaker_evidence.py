"""Offline evidence integration without models, devices or background threads."""
import queue
import unittest
from unittest.mock import Mock, patch
import numpy as np
from app.control import SpeakerTracker, EvidenceSource
from app.managers.listen_manager import ListenManager


class ListenSpeakerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.listener = ListenManager.__new__(ListenManager)
        m = self.listener
        m._vp_manager = Mock(current_model='offline')
        m._vp_manager.identify_speaker.return_value = ('alice', .8, {'alice': .8, 'bob': .2})
        m.similarity_threshold = .5
        m._presentation_manager = None
        m._ppt_manager = None
        m._last_speaker = None
        m._speaker_last_ts = 0
        m._speaker_streak = 0
        m.log = Mock()
        m.add_transcript = Mock()
        m._match_user_prompts = Mock(return_value=None)
        m._rescue_speaker = Mock(return_value=None)
        m._session_smooth_speaker = Mock(return_value=None)
        m._segment_queue = queue.Queue()
        m.set_speaker_tracker(SpeakerTracker(clock=lambda: self.now, max_evidence_age_s=5))
        self.events = []
        m._on_speaker_decision = lambda e, d: self.events.append((e, d))

    def identify(self, text='', meta=None):
        with patch('app.managers.listen_manager.time.monotonic', return_value=self.now):
            return self.listener._identify_and_execute(text, object(), utterance_s=.25, capture_meta=meta)

    def test_blank_text_confirms_raw_evidence(self):
        for text in ('', '  '):
            self.assertEqual(self.identify(text), {'status': 'processed', 'text': ''})
        self.assertTrue(self.events[-1][1].switched)
        self.assertTrue(all(e.source == EvidenceSource.VOICEPRINT for e, _ in self.events))
        self.listener._rescue_speaker.assert_not_called()
        self.listener._session_smooth_speaker.assert_not_called()

    def test_capture_before_queue_delay(self):
        audio = np.ones(16000, dtype=np.float32)
        with patch('app.managers.listen_manager.time.monotonic', return_value=100):
            self.listener._enqueue_work('segment', audio)
        kind, payload = self.listener._segment_queue.get_nowait()
        self.assertEqual(kind, 'segment')
        self.assertEqual(payload[1]['started_at'], 99)
        self.now = 106
        self.listener.process_audio_array = lambda audio, **kw: self.identify(meta=kw['capture_meta'])
        with patch('app.managers.listen_manager.np', np), patch('app.vad.get_speech_segments', return_value=[{'start': 0, 'end': 16000}]):
            self.listener._dispatch_server_segment(payload)
        self.assertEqual(self.events[-1][1].reason, 'stale_evidence')

    def test_rescue_and_smoothing_do_not_contaminate(self):
        self.listener._vp_manager.identify_speaker.return_value = (None, .45, {'alice': .45, 'bob': .2})
        for rescue in ('alice', None):
            self.listener._rescue_speaker.return_value = rescue
            self.listener._session_smooth_speaker.return_value = 'alice'
            result = self.identify('command')
            self.assertEqual(result['user'], 'alice')
            evidence, decision = self.events[-1]
            self.assertEqual(evidence.top1_score, .45)
            self.assertEqual(decision.reason, 'score_below_threshold')
            self.assertIsNone(decision.current_speaker)

    def test_relative_gate_respected(self):
        self.listener._vp_manager.identify_speaker.return_value = (None, .8, {'alice': .8, 'bob': .79})
        self.identify()
        self.assertIsNone(self.events[-1][0].candidate_user)
        self.assertEqual(self.events[-1][1].reason, 'no_candidate')

    def test_split_intervals(self):
        m = self.listener
        m._server_listening = True
        m._asr = Mock(current_model='offline', model_loaded={'offline': True})
        audio = np.ones(16000, dtype=np.float32)
        m._split_utterance = Mock(return_value=[audio[:4000], audio[4000:]])
        m._dispatch_array_single = Mock(return_value={})
        meta = {'audio_id': 'base', 'started_at': 99., 'ended_at': 100.}
        m.process_audio_array(audio, capture_meta=meta)
        parts = [c.kwargs['capture_meta'] for c in m._dispatch_array_single.call_args_list]
        for part in parts:
            self.assertIn("fence", part)
            self.assertEqual(part.pop("capture_ended_at"), 100.)
            part.pop("fence")
        self.assertEqual(parts, [dict(audio_id='base:0', started_at=99., ended_at=99.25),
                                 dict(audio_id='base:1', started_at=99.25, ended_at=100.)])

    def test_callback_failure_isolated(self):
        self.listener._on_speaker_decision = Mock(side_effect=RuntimeError('private'))
        self.assertEqual(self.identify(), {'status': 'processed', 'text': ''})


if __name__ == '__main__':
    unittest.main()
