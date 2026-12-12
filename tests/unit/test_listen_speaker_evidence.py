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

    def test_enqueue_uses_only_fresh_cache_without_network(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        client = Mock()
        client.fetch_fence.side_effect = RuntimeError('unreachable')
        m._presentation_router = SimpleNamespace(client=client)
        m._cached_fence = None
        m._cached_fence_lock = threading.Lock()
        audio = np.ones(16000, dtype=np.float32)
        m._enqueue_work('segment', audio)
        self.assertIsNone(m._segment_queue.get_nowait()[1][1]['fence'])
        client.fetch_fence.assert_not_called()
        client.fetch_fence.side_effect = None
        client.fetch_fence.return_value = {'fence_id':'f', 'target_generations':{'program':3}}
        with patch('app.managers.listen_manager.time.monotonic', return_value=100):
            m.refresh_fence_cache()
            client.fetch_fence.reset_mock()
            m._enqueue_work('segment', audio)
            fence = m._segment_queue.get_nowait()[1][1]['fence']
            self.assertEqual(fence['fence_id'], 'f')
            fence['target_generations']['program'] = 99
            self.assertEqual(m._capture_control_fence()['target_generations']['program'], 3)
            client.fetch_fence.assert_not_called()
        with patch('app.managers.listen_manager.time.monotonic', return_value=106):
            self.assertIsNone(m._capture_control_fence())
        client.fetch_fence.assert_not_called()

    def test_slow_refresher_does_not_block_capture_or_publish_after_stop(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()
        def slow_fetch(**kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test timed out')
            return {'fence_id':'late'}
        client = Mock()
        client.fetch_fence.side_effect = slow_fetch
        m._presentation_router = SimpleNamespace(client=client)
        m._cached_fence = None
        m._cached_fence_lock = threading.Lock()
        worker = threading.Thread(target=m._fence_refresher_loop, args=(stop,))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            # The actual fetch remains blocked until after enqueue has returned.
            m._enqueue_work('segment', np.ones(16000, dtype=np.float32))
            self.assertIsNone(m._segment_queue.get_nowait()[1][1]['fence'])
            self.assertEqual(client.fetch_fence.call_count, 1)
            stop.set()
        finally:
            stop.set()
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(m._cached_fence)

    def test_generation_notice_rejects_refresh_that_started_before_cut(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        prior = dict(boot_epoch='boot', recognition_session_id='sid',
                     target_generations={'program': 0}, fence_id='prior')
        current = dict(prior, target_generations={'program': 1}, fence_id='fresh')
        client = Mock()
        m._presentation_router = SimpleNamespace(client=client)
        m._cached_fence = prior
        m._cached_fence_lock = threading.Lock()
        m._speaker_video_controller = Mock()
        stop, wake = threading.Event(), threading.Event()
        client.wait_for_control_change.return_value = current
        def late(**kwargs):
            thread = threading.Thread(target=m._watch_control_changes, args=(client, stop, wake))
            thread.start()
            try:
                self.assertTrue(wake.wait(1))
            finally:
                stop.set()
                thread.join(2)
            return prior
        client.fetch_fence.side_effect = late
        self.assertIsNone(m.refresh_fence_cache())
        self.assertIsNone(m._capture_control_fence())
        m._speaker_video_controller.observe_fence.assert_called_once_with(None)
        client.fetch_fence.side_effect = None
        client.fetch_fence.return_value = current
        m.refresh_fence_cache()
        self.assertEqual(m._capture_control_fence()['fence_id'], 'fresh')

    def test_new_generation_cannot_escape_while_timeline_is_still_invalidating(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        entered, release = threading.Event(), threading.Event()
        m._cached_fence_lock = threading.Lock()
        m._cached_fence = dict(boot_epoch='boot',target_generations={'presentation':1})
        client = Mock()
        m._presentation_router = SimpleNamespace(client=client)
        client.fetch_fence.return_value = dict(boot_epoch='boot',target_generations={'presentation':2},
                                               fence_id='new')
        def block(epoch, generation):
            entered.set()
            release.wait(4)
        m._presentation_manager = SimpleNamespace(on_director_generation=block)
        worker = threading.Thread(target=m.refresh_fence_cache)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertIsNone(m._capture_control_fence())
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(m._capture_control_fence()['fence_id'], 'new')

    def test_browser_and_server_share_fence_refresher_lifecycle(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        m._state_lock = threading.Lock()
        m._browser_listening = False
        published = threading.Event()
        client = Mock()
        client.fetch_fence.return_value = {'fence_id': 'browser'}
        m._presentation_router = SimpleNamespace(client=client)
        m._cached_fence = None
        m._cached_fence_lock = threading.Lock()
        m._fence_refresher_stop = threading.Event()
        m._fence_refresher_wake = threading.Event()
        m._fence_refresher_thread = None
        m._server_listening = False
        m._server_lock = threading.Lock()
        m._pres_auto_lock = threading.Lock()
        m._server_stream = m._server_thread = m._dispatch_thread = None
        m._dispatch_gen = 0
        m._auto_start_presentation = Mock()
        refresh = m.refresh_fence_cache
        def observed_refresh(**kwargs):
            result = refresh(**kwargs)
            published.set()
            return result
        m.refresh_fence_cache = observed_refresh
        try:
            self.assertTrue(m.start_listen())
            self.assertTrue(published.wait(2))
            thread = m._fence_refresher_thread
            self.assertTrue(thread.is_alive())
            self.assertEqual(m._cached_fence['fence_id'], 'browser')
            def start_server():
                m._server_listening = True
                return True, 'Server listening started'
            with patch.object(m, '_do_start_server_listen', side_effect=start_server):
                self.assertTrue(m.start_server_listen()[0])
            self.assertTrue(m.stop_server_listen()[0])
            self.assertTrue(m.browser_listening)
            self.assertIs(m._fence_refresher_thread, thread)
            self.assertTrue(thread.is_alive())
            self.assertFalse(m._fence_refresher_stop.is_set())
            self.assertEqual(m._cached_fence['fence_id'], 'browser')
            m.stop_listen()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertIsNone(m._cached_fence)
        finally:
            m.browser_listening = m._server_listening = False
            m._sync_fence_refresher()
            if m._fence_refresher_thread:
                m._fence_refresher_thread.join(2)

    def test_concurrent_browser_stop_and_server_start_are_atomic(self):
        import threading
        from types import SimpleNamespace
        m = self.listener
        m._state_lock = threading.Lock()
        m._browser_listening = True
        m._server_listening = False
        m._server_lock = threading.Lock()
        m._cached_fence_lock = threading.Lock()
        m._cached_fence = {'fence_id': 'intact'}
        m._presentation_router = SimpleNamespace(client=Mock())
        m._auto_start_presentation = Mock()
        # The worker stays alive without replacing the sentinel cache.
        m._fence_refresher_loop = lambda stop: stop.wait(5)
        m._sync_fence_refresher()
        original = m._fence_thread
        barrier = threading.Barrier(2)
        entered, release = threading.Event(), threading.Event()
        errors = []
        def start_capture():
            m._server_listening = True
            entered.set()
            if not release.wait(2):
                raise RuntimeError('start release timed out')
            return True, 'Server listening started'
        def start():
            try:
                barrier.wait(2)
                m.start_server_listen()
            except BaseException as exc:
                errors.append(exc)
        def stop():
            try:
                barrier.wait(2)
                if not entered.wait(2):
                    raise RuntimeError('start entry timed out')
                # Start owns the lifecycle lock while stop attempts to enter it.
                release.set()
                m.stop_listen()
            except BaseException as exc:
                errors.append(exc)
        workers = [threading.Thread(target=start), threading.Thread(target=stop)]
        try:
            with patch.object(m, '_do_start_server_listen', side_effect=start_capture):
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(3)
            self.assertFalse(errors, errors)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertTrue(m.server_listening)
            self.assertIs(m._fence_thread, original)
            self.assertTrue(m._fence_thread.is_alive())
            self.assertFalse(m._fence_stop_event.is_set())
            self.assertEqual(m._cached_fence, {'fence_id': 'intact'})
        finally:
            release.set()
            with m._lifecycle_lock():
                m.browser_listening = m._server_listening = False
                m._sync_fence_refresher_locked()
            original.join(2)

    def test_speaker_callback_receives_capture_fence(self):
        callback = Mock()
        self.listener._on_speaker_decision = callback
        fence = {'fence_id':'captured'}
        self.identify(meta=dict(audio_id='clip', started_at=99., ended_at=100., fence=fence))
        self.assertEqual(callback.call_args.kwargs, {'frozen_fence':fence})

    def test_stack_normal_binding_submits_goto_with_frozen_capture(self):
        from app.control.director_client import RemotePresentationProxy
        from app.managers.ppt_manager import invalidate_ppt_binding_cache
        m = self.listener
        client = Mock()
        client.submit_proposal.return_value = {'status':'completed', 'reason':''}
        m._presentation_router = RemotePresentationProxy(client)
        m.add_emit_log = Mock()
        fence = {'boot_epoch':'b', 'recognition_session_id':'s', 'fence_id':'f',
                 'target_generations':{'presentation':7}}
        meta = dict(audio_id='clip', started_at=99., ended_at=100., fence=fence)
        invalidate_ppt_binding_cache()
        try:
            with patch('app.managers.ppt_manager.storage.get_ppt_bindings', return_value=[{'prompt':'opening', 'page':3, 'click':2}]):
                result = self.identify('opening', meta)
            self.assertEqual(result['status'], 'executed')
            proposal = client.submit_proposal.call_args.args[0]
            self.assertEqual(proposal['source'], 'auto')
            self.assertEqual(proposal['action_kind'], 'goto')
            self.assertEqual(proposal['desired_state'], {'page':3, 'click':2})
            self.assertEqual(proposal['fence_id'], 'f')
            self.assertEqual(proposal['expected_generation'], 7)
            client.fetch_fence.assert_not_called()
        finally:
            invalidate_ppt_binding_cache()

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
