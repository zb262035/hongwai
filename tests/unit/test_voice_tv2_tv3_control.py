"""Offline TV2 relative commands and opt-in TV3 speaker gate coverage."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import storage
from app.api import routes
from app.managers.listen_manager import ListenManager
from app.managers.presentation_manager import PresentationManager


class VoiceGateTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:', check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)')
        self.db = patch.object(storage, '_get_conn', return_value=self.conn)
        self.db.start()
        routes.invalidate_cache('get_tv3_speaker_gate', 'get_speaker_video_bindings')

    def tearDown(self):
        self.db.stop()
        self.conn.close()
        routes.invalidate_cache('get_tv3_speaker_gate', 'get_speaker_video_bindings')

    def test_persistence(self):
        self.assertIs(storage.get_tv3_speaker_gate(), False)
        for value in (True, False):
            self.assertIs(storage.set_tv3_speaker_gate(value), value)
            self.assertIs(storage.get_tv3_speaker_gate(), value)
        for value in (0, 1, 'true', None):
            with self.assertRaisesRegex(ValueError, 'Invalid tv3_speaker_gate'):
                storage.set_tv3_speaker_gate(value)

    def test_routes(self):
        app = FastAPI()
        app.include_router(routes.router)
        with TestClient(app) as client, \
                patch.object(storage, 'get_speaker_video_bindings', return_value=[]), \
                patch.dict(routes._managers, {'speaker_tracker': None}):
            self.assertEqual(client.get('/api/presentation/voice_gate').json(), {'enabled': False})
            for enabled in (True, False):
                response = client.put('/api/presentation/voice_gate', json={'enabled': enabled})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'enabled': enabled})
                self.assertEqual(client.get('/api/presentation/voice_gate').json(), {'enabled': enabled})
                self.assertIs(client.get('/api/speaker_video/bindings').json()['tv3_speaker_gate'], enabled)
            self.assertEqual(client.put('/api/presentation/voice_gate', json={'enabled': 'true'}).status_code, 422)


class RelativeVoiceTests(unittest.TestCase):
    def test_matching(self):
        cases = {'下一页': 'next', '请翻到下一张': 'next', '上一页': 'prev',
                 '返回上一页': 'prev', '不要下一页': None, '别翻上一页': None,
                 '上一页还是下一页': None, '普通聊天': None}
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(ListenManager._match_relative_ppt_command(text), expected)

    def listener(self, user):
        m = ListenManager.__new__(ListenManager)
        m._vp_manager = Mock()
        m._vp_manager.identify_speaker.return_value = (user, .8 if user else .2, {})
        m.similarity_threshold = .5
        m._presentation_manager = None
        m._ppt_manager = Mock()
        m._ppt_manager.match_ppt_prompt.return_value = (None, None, 0)
        m._presentation_router = Mock(is_remote=False, authority=None)
        m._presentation_router.execute.return_value = (True, 'OK')
        m._last_speaker = None
        m._speaker_last_ts = 0
        m._speaker_streak = 0
        for name in ('log', 'add_transcript', 'add_emit_log'):
            setattr(m, name, Mock())
        for name in ('_rescue_speaker', '_session_smooth_speaker', '_match_user_prompts'):
            setattr(m, name, Mock(return_value=None))
        return m

    def test_unidentified_cannot_step_or_switch_tv2(self):
        m = self.listener(None)
        m._presentation_manager = Mock(active=True, rehearsing=False)
        m._presentation_manager.handle_text.return_value = (False, None)
        for text in ('下一页', '看大屏幕'):
            m._identify_and_execute(text, object())
        m._presentation_router.execute.assert_not_called()
        m._match_user_prompts.assert_not_called()

    def test_final_anchor_executes_before_waiting_for_voiceprint(self):
        m = self.listener(None)
        pm = m._presentation_manager = PresentationManager()
        pm._active = True
        pm._deck_page = 1
        pm._merged = [dict(anchor='专注手语翻译', username='alice', page=2, click=0)]
        voiceprint_future = Mock()

        def rejected_voiceprint(timeout):
            self.assertEqual(pm._deck_page, 2)
            m._presentation_router.execute.assert_called_once()
            return None, 900

        voiceprint_future.result.side_effect = rejected_voiceprint
        with patch.object(storage, 'get_tv3_speaker_gate', return_value=True):
            out = m._identify_and_execute('我们专注手语翻译', None, voiceprint_future=voiceprint_future, asr_ms=50)
        self.assertEqual(out['status'], 'executed')
        self.assertEqual(out['actions'], [{'type': 'PPT', 'success': True, 'page': 2, 'click': 0}])
        m._match_user_prompts.assert_not_called()

    def test_verified_relative_commands(self):
        for text, action in (('下一页', 'next'), ('返回上一页', 'prev')):
            m = self.listener('alice')
            result = m._identify_and_execute(text, object())
            args, kwargs = m._presentation_router.execute.call_args
            self.assertEqual(args[0], action)
            self.assertEqual(kwargs['source'], 'auto')
            self.assertEqual(result['status'], 'executed')
            self.assertEqual(result['matched_prompt'], action)

    def test_relative_commands_suppressed_in_dry_run_rehearsing_or_paused(self):
        for pm_kwargs in (
            dict(active=True, dry_run=True, rehearsing=False, _voice_paused=False),
            dict(active=False, dry_run=False, rehearsing=True, _voice_paused=False),
            dict(active=True, dry_run=False, rehearsing=False, _voice_paused=True),
        ):
            with self.subTest(pm=pm_kwargs), patch.object(storage, 'get_tv3_speaker_gate', return_value=True):
                m = self.listener('alice')
                m._presentation_manager = Mock(**pm_kwargs)
                m._presentation_manager.handle_text.return_value = (False, None)
                m._identify_and_execute('下一页', object())
                m._presentation_router.execute.assert_not_called()

    def test_active_timeline_preserves_keyword_only_when_gate_off(self):
        pm_kwargs = dict(active=True, dry_run=False, rehearsing=False, _voice_paused=False)
        for gate_patch, should_step in (
            (dict(return_value=False), False),
            (dict(side_effect=RuntimeError('db busy')), False),
            (dict(return_value=True), True),
        ):
            with self.subTest(gate=gate_patch), patch.object(storage, 'get_tv3_speaker_gate', **gate_patch):
                m = self.listener('alice')
                m._presentation_manager = Mock(**pm_kwargs)
                m._presentation_manager.handle_text.return_value = (False, None)
                m._identify_and_execute('下一页', object())
                if should_step:
                    m._presentation_router.execute.assert_called_once()
                    self.assertEqual(m._presentation_router.execute.call_args[0][0], 'next')
                else:
                    m._presentation_router.execute.assert_not_called()

    def test_queued_live_anchor_ignores_relative_command_setting(self):
        m = self.listener('alice')
        m._presentation_manager = Mock()
        m._presentation_manager.can_commit_hit.return_value = True
        payload = ({'position': 0, 'page': 2, 'click': 0, 'anchor': '第一部分', 'username': 'alice'}, {})
        with patch.object(storage, 'get_tv3_speaker_gate', return_value=True):
            m._handle_live_anchor(payload)
            m._presentation_router.execute.assert_called_once()
        m._presentation_router.execute.reset_mock()
        with patch.object(storage, 'get_tv3_speaker_gate', side_effect=RuntimeError('db busy')):
            self.assertIs(m._relative_ppt_enabled_during_timeline(), False)
            m._handle_live_anchor(payload)
            m._presentation_router.execute.assert_called_once()


class VoiceDirectorStaticTests(unittest.TestCase):
    def test_control_panel_and_voice_launcher(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        html = (root / 'templates' / 'index.html').read_text(encoding='utf-8')
        for marker in ('director-voice-card', 'tv3-speaker-gate-cb', 'sv-mode',
                       'audio-tracks-card', 'mt-tracks-table', 'mt-bleed-enabled',
                       'guide-page', 'video-page', 'audio-page', 'studio-disarm-btn', 'overlay-editor-modal', 'studio-cast-card',
                       'style.css?v=20261209e', 'app-manage.js?v=20261212hk1', 'app-listen.js?v=20261209c', 'app-studio.js?v=20261212hk1',
                       'studio-hotkeys', 'hk-resume', 'hotkeys.css?v=20261212hk1', 'app-hotkeys.js?v=20261212hk1',
                       '<option value="2" selected>'):
            self.assertIn(marker, html)
        for marker in ('com-select', 'bindCom', '红外编码 (HEX)', '未绑定红外码或PPT',
                       'Operator token', 'Draft Preview', 'Add Source', 'DPAPI'):
            self.assertNotIn(marker, html)
        self.assertIn('app-core.js?v=20261207b', html)
        js = (root / 'static' / 'js' / 'modules' / 'app-manage.js').read_text(encoding='utf-8')
        self.assertIn("response.status === 401", js)
        self.assertIn("window.location.assign('/auth')", js)
        launcher = root / 'start-director-voice.bat'
        self.assertTrue(launcher.is_file())
        content = launcher.read_bytes()
        self.assertIn(b'--preload-models', content)
        self.assertIn(b'\r\n', content)
        self.assertNotIn(b'\n', content.replace(b'\r\n', b''))
        self.assertNotIn(b'\r', content.replace(b'\r\n', b''))


class PromptTV2Tests(RelativeVoiceTests):
    def controller(self):
        from app.control.speaker_video import SpeakerVideoController
        self.now = 100.0
        self.client = Mock()
        self.client.submit_proposal.return_value = {'status': 'completed'}
        return SpeakerVideoController(self.client, clock=lambda: self.now)

    fence = {'boot_epoch': 'boot', 'recognition_session_id': 'session',
             'fence_id': 'fence', 'target_generations': {'program': 3}}

    def trigger(self, c, source='ASR', **kwargs):
        return c.trigger_prompt_switch('alice', '看大屏幕', audio_id='audio',
            ended_at=self.now, frozen_fence=kwargs.pop('frozen_fence', self.fence), source=source, **kwargs)

    @patch.object(storage, 'get_speaker_video_binding', return_value={'enabled': True, 'source_id': 'win_1'})
    @patch.object(storage, 'get_auto_video_mode', return_value='live')
    def test_three_paths_debounce_and_same_speaker_can_repeat(self, mode, binding):
        c = self.controller()
        self.assertEqual(self.trigger(c, 'KWS')['action'], 'completed')
        for source in ('流式', 'ASR'):
            self.assertEqual(self.trigger(c, source)['action'], 'debounced')
        self.client.submit_proposal.assert_called_once()
        proposal = self.client.submit_proposal.call_args.args[0]
        self.assertEqual(proposal['desired_state'], {'source_id': 'win_1'})
        self.assertEqual(proposal['target'], 'program')
        self.assertEqual(proposal['action_kind'], 'select_source')
        self.assertTrue(proposal['evidence_id'].startswith('prompt:'))
        self.now += 2.6
        self.assertEqual(self.trigger(c)['action'], 'completed')
        self.assertEqual(self.client.submit_proposal.call_count, 2)

    @patch.object(storage, 'get_speaker_video_binding', return_value={'enabled': True, 'source_id': 'win_1'})
    @patch.object(storage, 'get_auto_video_mode', return_value='live')
    def test_rejection_does_not_debounce_and_errors_are_sanitized(self, mode, binding):
        c = self.controller()
        for reason in ('disarmed', 'source_offline', 'target_locked', 'manual_suppressed', 'SECRET'):
            self.client.submit_proposal.return_value = {'status': 'rejected', 'reason': reason}
            out = self.trigger(c)
            self.assertEqual(out['action'], 'rejected')
            self.assertNotIn('SECRET', str(out))
            if reason != 'SECRET':
                self.assertEqual(out['reason'], reason)
        self.client.submit_proposal.return_value = {'status': 'completed'}
        self.assertEqual(self.trigger(c)['action'], 'completed')

    @patch.object(storage, 'get_speaker_video_binding', return_value={'enabled': True, 'source_id': 'win_1'})
    @patch.object(storage, 'get_auto_video_mode', return_value='live')
    def test_fence_and_capture_age_fail_closed(self, mode, binding):
        c = self.controller()
        for field in ('boot_epoch', 'recognition_session_id', 'fence_id', 'target_generations'):
            fence = dict(self.fence)
            fence.pop(field)
            self.assertEqual(self.trigger(c, frozen_fence=fence)['reason'], 'missing_frozen_fence')
        out = c.trigger_prompt_switch('alice', '看大屏幕', audio_id='old', ended_at=90,
                                      frozen_fence=self.fence)
        self.assertEqual(out['reason'], 'stale_capture_age')
        self.client.submit_proposal.assert_not_called()

    def test_normal_speech_no_switch_and_prompt_statuses(self):
        for mode, binding, expected in (
            ('live', {'enabled': True, 'source_id': 'win_1'}, 'executed'),
            ('off', None, 'tv2_off'), ('live', None, 'no_binding')):
            with self.subTest(mode=mode, binding=binding), \
                    patch.object(storage, 'get_auto_video_mode', return_value=mode), \
                    patch.object(storage, 'get_speaker_video_binding', return_value=binding):
                c = self.controller()
                m = self.listener('alice')
                m.set_speaker_video_controller(c)
                m._fire_ir_for_prompt = Mock()
                m._speaker_tracker = Mock()
                m._speaker_tracker.ingest.return_value = Mock()
                m._on_speaker_decision = None
                meta = {'audio_id': 'audio', 'started_at': 99, 'ended_at': 100, 'fence': self.fence}
                m._identify_and_execute('普通聊天', object(), capture_meta=meta)
                self.client.submit_proposal.assert_not_called()
                self.assertFalse(any('声纹追踪' in str(call) for call in m.log.call_args_list))
                m._match_user_prompts.return_value = '看大屏幕'
                out = m._identify_and_execute('请看大屏幕', object(), capture_meta=meta)
                self.assertEqual(out['status'], expected)
                self.assertEqual(out['actions'][0]['type'], 'TV2')
                m._fire_ir_for_prompt.assert_not_called()

    def test_kws_list_and_user_binding_guard(self):
        import numpy as np
        m = self.listener('alice')
        m._identify_from_audio = Mock(return_value=('alice', .9, {'alice': .9}))
        m._trigger_tv2_for_prompt = Mock()
        m._fire_ir_for_prompt = Mock()
        m._match_user_prompts.return_value = None
        m._execute_kws_hit(['看大屏幕'], audio=np.ones(8000))
        m._trigger_tv2_for_prompt.assert_not_called()
        m._match_user_prompts.return_value = '看大屏幕'
        m._execute_kws_hit(['看大屏幕'], audio=np.ones(8000))
        m._trigger_tv2_for_prompt.assert_called_once()
        m._fire_ir_for_prompt.assert_not_called()

    @patch.object(storage, 'get_auto_video_mode', return_value='shadow')
    @patch.object(storage, 'get_speaker_video_binding', return_value={'enabled': True, 'source_id': 'win_1'})
    def test_shadow_records_prompt_and_debounces(self, binding, mode):
        import json
        import tempfile
        from pathlib import Path
        c = self.controller()
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            c.shadow_log_path = Path(temp) / 'shadow.jsonl'
            self.assertEqual(self.trigger(c, 'KWS')['action'], 'shadow')
            self.assertEqual(self.trigger(c)['action'], 'debounced')
            record = json.loads(c.shadow_log_path.read_text(encoding='utf-8'))
            self.assertEqual((record['trigger'], record['prompt'], record['source']),
                             ('prompt', '看大屏幕', 'KWS'))
            self.client.submit_proposal.assert_not_called()

    def test_enqueue_freezes_fresh_capture_metadata(self):
        import queue
        import numpy as np
        m = self.listener('alice')
        m._segment_queue = queue.Queue()
        m._capture_control_fence = Mock(return_value=self.fence)
        for source in ('KWS', '流式'):
            m._enqueue_work('kws', ('看大屏幕', source, np.ones(8000), {'track_id': 'one'}))
            _, payload = m._segment_queue.get_nowait()
            meta = payload[3]
            self.assertTrue(meta['audio_id'])
            self.assertAlmostEqual(meta['ended_at'] - meta['started_at'], .5)
            self.assertEqual(meta['fence'], self.fence)
        self.assertEqual(m._capture_control_fence.call_count, 2)

    def test_real_bound_prompt_substring_matching(self):
        m = self.listener('alice')
        del m._match_user_prompts
        m._get_cached_prompts = Mock(return_value=[('看大屏幕', '看大屏幕', set('看大屏幕'), '')])
        self.assertEqual(m._match_user_prompts('alice', '请看大屏幕'), '看大屏幕')

    def test_sidecar_enqueues_each_kws_hit(self):
        import sys
        import numpy as np
        from types import SimpleNamespace
        m = self.listener('alice')
        m._live_track_policy = Mock(return_value=(True, ('alice',), True))
        m._enqueue_work = Mock()
        kws = Mock()
        kws.feed.return_value = ['看大屏幕', '请看屏幕']
        factory = Mock(return_value=kws)
        factory.available.return_value = True
        stream = Mock()
        stream.available.return_value = False
        m._all_bound_prompts = Mock(return_value=['看大屏幕'])
        with patch.dict(sys.modules, {'app.kws_sherpa': SimpleNamespace(KwsStream=factory),
                                     'app.asr_stream': SimpleNamespace(ParaformerStream=stream)}):
            callback, reset = m._build_single_track_sidecar()
        cfg = SimpleNamespace(track_id='one', candidate_users=('alice',), verify_voiceprint=True, adapter='fake')
        self.assertIsNotNone(callback)
        with patch('app.managers.listen_manager.np', np):
            callback(cfg, np.ones(100), True, [np.ones(8000)])
        self.assertEqual([c.args[1][0] for c in m._enqueue_work.call_args_list], ['看大屏幕', '请看屏幕'])


if __name__ == '__main__':
    unittest.main()
