import asyncio
import ast
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from app.managers.presentation_manager import PresentationManager
from app.managers.listen_manager import ListenManager
from app.managers.presentation_router import PresentationRouter
from app.api import routes
from app import storage


def pres():
    p = PresentationManager()
    p._active = True
    p._deck_page = 1
    p._merged = [dict(anchor='alpha', page=2, click=0, username='role')]
    return p


def offline_listener(manager):
    listener = ListenManager.__new__(ListenManager)
    listener._presentation_manager = manager
    listener._ppt_manager = Mock()
    listener._vp_manager = Mock()
    listener._vp_manager.identify_speaker.return_value = ('speaker', .9, {})
    listener.similarity_threshold = .5
    listener._last_speaker = None
    listener._speaker_last_ts = 0
    listener._speaker_streak = 0
    listener._match_user_prompts = Mock(return_value=None)
    listener._ppt_goto = Mock(return_value=(False, 'fail'))
    listener.log = Mock()
    listener.add_transcript = Mock()
    listener.add_emit_log = Mock()
    return listener


class ProgressTests(unittest.TestCase):
    def setUp(self):
        context = patch('app.storage.get_tv3_speaker_gate', return_value=False)
        context.start()
        self.addCleanup(context.stop)

    def test_candidates_preserve_progress_and_near_miss(self):
        p = pres()
        p._near_miss = dict(position=0, ts=time.time(), score=.6)
        p._near_miss_streak = {0: .6}
        for candidate in (lambda: p.handle_text('alpha', commit=False)[1],
                          lambda: p.handle_live_text('alpha', commit=False),
                          lambda: p.confirm_near_miss(commit=False)):
            self.assertEqual(candidate()['position'], 0)
            self.assertEqual((p._progress, p._deck_page), (-1, 1))
            self.assertIsNotNone(p._near_miss)
            self.assertEqual(p._near_miss_streak, {0: .6})
        self.assertIsNotNone(p.commit_hit(0, p._merged[0]))
        self.assertIsNone(p.commit_hit(0, p._merged[0]))
        self.assertFalse(p.can_commit_hit(0))

    def test_live_failure_retry_and_stale_queue(self):
        p = pres()
        seg = p.handle_live_text('alpha', commit=False)
        fake = offline_listener(p)
        fake._handle_live_anchor((seg, 'old-speaker'))
        self.assertEqual((p._progress, p._deck_page), (-1, 1))
        self.assertEqual(fake.add_emit_log.call_args.args[0], 'role')
        fake._ppt_goto.return_value = True, 'ok'
        fake._handle_live_anchor((seg, None))
        self.assertEqual((p._progress, p._deck_page), (0, 2))
        fake._ppt_goto.reset_mock()
        fake._handle_live_anchor((seg, None))
        fake._ppt_goto.assert_not_called()

    def test_queued_live_anchor_respects_manual_suppression_and_pause(self):
        for action in ('manual', 'pause'):
            with self.subTest(action=action):
                p = pres()
                seg = p.handle_live_text('alpha', commit=False)
                fake = offline_listener(p)
                if action == 'manual':
                    p._actual_state = Mock(return_value=(1, 0))
                    p.on_manual_jump(None)
                    self.assertTrue(p._manual_reobserve_pending)
                else:
                    p.set_voice_paused(True)
                fake._handle_live_anchor((seg, None))
                fake._ppt_goto.assert_not_called()
                self.assertEqual((p._progress, p._deck_page), (-1, 1))

    def test_pass_two_failure_retry(self):
        p = pres()
        fake = offline_listener(p)
        fake._identify_and_execute('alpha', object())
        self.assertEqual((p._progress, p._deck_page), (-1, 1))
        fake._ppt_goto.return_value = True, 'ok'
        fake._identify_and_execute('alpha', object())
        self.assertEqual((p._progress, p._deck_page), (0, 2))

    def test_manual_immediate_and_pending(self):
        p = pres()
        p._actual_state = Mock(return_value=(1, 0))
        p.on_manual_jump(None)
        self.assertTrue(p._manual_reobserve_pending)
        self.assertFalse(p.handle_text('alpha')[0])
        self.assertIsNone(p.handle_live_text('alpha'))
        p._actual_state.return_value = (3, 0)
        p._poll_once()
        self.assertEqual(p._deck_page, 3)
        self.assertFalse(p._manual_reobserve_pending)
        self.assertEqual(p._manual_suppress_until, 0)
        p._actual_state.return_value = (4, 0)
        p.on_manual_jump(None)
        self.assertEqual(p._deck_page, 4)
        self.assertFalse(p._manual_reobserve_pending)

    def test_misheard_short_anchor_allows_exact_recovery_one_page_later(self):
        p = pres()
        p._deck_page = 18
        p._merged = [dict(anchor=anchor, page=page, click=0, username=user)
                     for anchor, page, user in (
                         ('自检完成', 19, '模型'), ('进行训练', 20, '全栈'), ('前端管理页面', 21, '模型'))]
        self.assertIsNone(p.handle_live_text('自己完成全部'))
        self.assertFalse(p.handle_text('自己完成全部', username='模型')[0])
        self.assertEqual(p.confirm_near_miss(commit=False)['page'], 19)
        self.assertFalse(p.handle_text('进行了训练', username='全栈')[0])
        self.assertIsNone(p.handle_live_text('对设计了一个前端管理页面'))
        hit = p.handle_live_text('模型设计已经完成想进行训练还需要配套的训练脚本')
        self.assertEqual(hit['page'], 20)
        self.assertFalse(p.handle_text('自检完成全部')[0])
        self.assertEqual(p.handle_text('对设计了一个前端管理页面')[1]['page'], 21)

    def test_short_single_homophone_is_bounded_to_waiting_next_page(self):
        p = pres()
        p._merged = [dict(anchor='模型微调', page=2, click=0, username='模型')]
        self.assertIsNone(p.handle_live_text('模型维调'))
        self.assertFalse(p.handle_text('不要模型维调')[0])
        self.assertFalse(p.handle_text('模型大调')[0])
        self.assertTrue(p.handle_text('下面准备模型维调工作')[1]['homophone'])
        self.assertFalse(p.handle_text('下面准备模型维调工作')[0])
        p = pres()
        p._merged = [dict(anchor='模型微调', page=3, click=0, username='模型')]
        self.assertFalse(p.handle_text('下面准备模型维调工作')[0])
        self.assertTrue(p.handle_text('下面准备模型微调工作')[0])

    def test_remote_rewind_replays_opening_and_ignores_stale_receipts(self):
        p = pres()
        p._merged = [dict(anchor=anchor, page=page, click=0, username='全栈')
                     for anchor, page in (('专注手语翻译', 2), ('开始工作', 3))]

        def observation(page, seq):
            return dict(connected=True, backend='native', deck_id='demo', connection_epoch=1,
                        page=page, obs_seq=seq)

        self.assertTrue(p.sync_from_observation(observation(1, 1)))
        opening = p.handle_live_text('我们专注手语翻译', commit=False)
        p.commit_hit(opening['position'], opening, observation=observation(2, 3))
        self.assertFalse(p.sync_from_observation(observation(1, 2)))
        pending = p.handle_live_text('回到自己的工位开始工作', commit=False)
        self.assertTrue(p.sync_from_observation(observation(1, 4)))
        self.assertEqual((p._deck_page, p._progress), (1, -1))
        self.assertFalse(p.can_commit_hit(pending['position'], pending))
        self.assertIsNone(p.commit_hit(opening['position'], opening, observation=observation(2, 3)))
        self.assertEqual(p.handle_text('我们是专注手语翻译的团队')[1]['page'], 2)
        self.assertEqual(p.handle_text('回到自己的工位开始工作')[1]['page'], 3)

    def test_local_rewind_requires_confirmed_observation(self):
        p = pres()
        self.assertTrue(p.handle_text('alpha')[0])
        p._actual_state = Mock(return_value=(1, 0))
        p._poll_once()
        self.assertEqual((p._deck_page, p._progress), (2, 0))
        p._poll_once()
        self.assertEqual((p._deck_page, p._progress), (1, -1))
        self.assertTrue(p.handle_text('alpha')[0])

    def test_backend_status(self):
        p = pres()
        router = p._presentation_router = PresentationRouter(Mock(), Mock())
        for backend in (None, 'native', 'html'):
            if backend: router.select(backend)
            status = p.status()
            self.assertEqual(status['backend'], backend)
            self.assertEqual(status['bridge_sticky'], backend == 'html')


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_backend_validation(self):
        p = Mock()
        p.start.return_value = True, 'ok'
        with patch.dict(routes._managers, dict(presentation=p,
                        presentation_router=PresentationRouter(Mock(), Mock())), clear=True):
            with self.assertRaises(routes.HTTPException) as ctx:
                await routes.start_presentation(routes.PresentationPositionRequest(dry_run=False))
            self.assertEqual(ctx.exception.status_code, 400)
            p.start.assert_not_called()
            await routes.start_presentation(routes.PresentationPositionRequest(dry_run=True))
            p.start.assert_called_once()

    async def test_near_miss_failure_retry(self):
        p = pres()
        p._near_miss = dict(position=0, ts=time.time(), score=.6)
        listen = SimpleNamespace(_ppt_goto=Mock(return_value=(False, 'fail')))
        with patch.dict(routes._managers, dict(presentation=p, listen=listen), clear=True):
            await routes.confirm_near_miss()
            self.assertEqual((p._progress, p._deck_page), (-1, 1))
            self.assertIsNotNone(p._near_miss)
            listen._ppt_goto.return_value = True, 'ok'
            await routes.confirm_near_miss()
            self.assertEqual((p._progress, p._deck_page), (0, 2))
            self.assertIsNone(p._near_miss)

    async def test_html_manual_hooks(self):
        p = Mock()
        target = Mock()
        target.execute.return_value = True, 'ok'
        with patch.dict(routes._managers, dict(presentation=p, presentation_router=target), clear=True), patch.object(routes, 'invalidate_cache') as cache:
            await routes.html_ppt_goto(routes.HtmlGotoRequest(page=2, click=0))
            await routes.html_ppt_step(routes.HtmlStepRequest(direction=1))
            self.assertEqual(p.on_manual_jump.call_count, 2)
            p.on_manual_jump.assert_called_with(None)
            self.assertEqual(cache.call_count, 2)
            cache.assert_called_with('get_ppt_status', 'presentation_status')


class StorageTests(unittest.TestCase):
    def test_dead_thread_and_exit_cleanup_close_handles(self):
        with tempfile.TemporaryDirectory(dir='.') as tmp, patch.object(storage, 'DB_PATH', str(Path(tmp)/'test.db')), patch.object(storage, '_local', threading.local()), patch.object(storage, '_connection_registry', {}), patch.object(storage, '_last_reap', time.monotonic()):
            old = []
            t = threading.Thread(target=lambda: old.append(storage._get_conn()))
            t.start(); t.join()
            storage._last_reap = 0
            storage._get_conn()
            with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed database'):
                old[0].execute('SELECT 1')
            t = threading.Thread(target=lambda: old.append(storage._get_conn()))
            t.start(); t.join()
            storage.close_all_connections()
            with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed database'):
                old[1].execute('SELECT 1')

    def test_template_and_queue(self):
        self.assertNotIn('presentation-target.js', Path('templates/html_test.html').read_text(encoding='utf-8'))
        self.assertNotIn('apiBaseInput', Path('templates/manual.html').read_text(encoding='utf-8'))
        tree = ast.parse(Path('app/main.py').read_text(encoding='utf-8'))
        self.assertTrue(any(isinstance(n, ast.Import) and any(a.name == 'queue' for a in n.names) for n in tree.body))
