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
        hint = p._near_miss
        for candidate in (lambda: p.handle_text('alpha', commit=False)[1],
                          lambda: p.handle_live_text('alpha', commit=False),
                          lambda: p.confirm_near_miss(commit=False)):
            self.assertEqual(candidate()['position'], 0)
            self.assertEqual((p._progress, p._deck_page), (-1, 1))
            self.assertIs(p._near_miss, hint)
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

    def test_field_transcripts_with_partial_anchors_do_not_advance(self):
        cases = (
            ('工程师回到工位', 25, .30, '好采集完毕请智能体工程师去做模型微调知道'),
            ('接下来进入', 33, .50, '接下来我再来讲解一下在安全方面是怎么做的'),
            ('全程手语翻译', 9, .50, '三个就是双屏手语翻译终端'),
            ('全程手语翻译', 9, .50, '手语翻译'),
            ('一个里程碑', 10, .50, '这里手语转本是整个项目最难的地方我们把它拆解成三个里程'),
            ('接下来进入', 33, .30, '接下来'),
        )
        for anchor, page, threshold, transcript in cases:
            with self.subTest(anchor=anchor, transcript=transcript):
                p = pres()
                p._deck_page = page - 1
                p._merged = [dict(anchor=anchor, page=page, click=0, threshold=threshold)]
                for _ in range(2):
                    self.assertEqual(p.handle_text(transcript), (False, None))
                self.assertIsNone(p.confirm_near_miss(commit=False))
                self.assertEqual((p._progress, p._deck_page), (-1, page - 1))
                self.assertEqual(p.handle_text(anchor)[1]['page'], page)

    def test_final_after_live_hit_requires_evidence_for_next_anchor(self):
        transcript = '但我们认为技术不应该只算经济账更应该服务于社会于是在老师的支持下'
        p = pres()
        p._deck_page = 5
        p._merged = [dict(anchor='老师的支持', page=6, click=0),
                     dict(anchor='立项不是仅凭', page=7, click=0, threshold=.30)]
        live = p.handle_live_text(transcript, commit=False)
        self.assertEqual(live['page'], 6)
        p.commit_hit(live['position'], live)
        self.assertEqual(p.handle_text(transcript), (False, None))
        self.assertEqual((p._progress, p._deck_page), (0, 6))
        self.assertEqual(p.handle_text(transcript + '立项不是仅凭一时热情')[1]['page'], 7)

    def test_omission_requires_compact_coverage_and_still_allows_one_missing_character(self):
        p = pres()
        p._merged = [dict(anchor='整体架构设计', page=2, click=0, threshold=.40)]
        self.assertEqual(p.handle_text('整体稍后再说接下来讨论具体问题架构设'), (False, None))
        self.assertEqual(p.handle_text('整体不同设计'), (False, None))
        matched, hit = p.handle_text('我们整体新的架设计完成这部分内容')
        self.assertTrue(matched)
        self.assertTrue(hit['omit_hit'])
        self.assertEqual(hit['omit_cover'], .833)

    def test_low_configured_threshold_still_allows_single_substitution(self):
        p = pres()
        p._merged = [dict(anchor='一个里程碑', page=2, click=0, threshold=.50)]
        self.assertEqual(p.handle_text('一个里程杯')[1]['page'], 2)

    def test_omission_rejects_three_missing_characters_even_at_eighty_percent_coverage(self):
        p = pres()
        p._merged = [dict(anchor='甲乙丙丁戊己庚辛壬癸子丑寅卯辰', page=2, click=0, threshold=.30)]
        self.assertEqual(p.handle_text('开头甲乙丙丁戊换庚辛壬换子丑寅换辰结尾其他无关内容'),
                         (False, None))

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

    def test_consecutive_final_near_matches_require_fresh_evidence(self):
        for interruption in ('今天介绍机器视觉算法', '不要设备自检完成', '别设备自检完', '进行训练'):
            with self.subTest(interruption=interruption):
                p = pres()
                p._deck_page = 18
                p._merged = [dict(anchor='设备自检完成', threshold=.85, page=19, click=0),
                             dict(anchor='进行训练', page=21, click=0)]
                self.assertFalse(p.handle_text('自检完成')[0])
                self.assertFalse(p.handle_text(interruption)[0])
                self.assertFalse(p.handle_text('自检完成')[0])
                self.assertEqual(p.confirm_near_miss(commit=False)['page'], 19)
                self.assertIsNone(p.handle_live_text('自检完成'))
                hit, candidate = p.handle_text('自检完成', commit=False)
                self.assertTrue(hit and candidate['auto_confirmed'])
                self.assertEqual((p._progress, p._deck_page), (-1, 18))
                self.assertFalse(p.handle_text('请接着介绍')[0])
                self.assertFalse(p.handle_text('自检完成')[0])
                self.assertTrue(p.handle_text('自检完成')[1]['auto_confirmed'])
                self.assertFalse(p.handle_text('自检完成')[0])

    def test_negated_long_anchor_cannot_fire_via_ordered_coverage_or_similarity(self):
        for threshold in (.65, .85, .95):
            for phrase in ('设备还没自检完成', '设备不要自检完成', '不要设备自检完',
                           '设备没有自检完成', '设备自检没有完成', '设备自检未完成'):
                with self.subTest(threshold=threshold, phrase=phrase):
                    p = pres()
                    p._merged = [dict(anchor='设备自检完成', threshold=threshold, page=2, click=0)]
                    for _ in range(2):
                        self.assertFalse(p.handle_text(phrase)[0])
                    self.assertIsNone(p.confirm_near_miss())

    def test_affirmative_corrections_and_filler_still_advance(self):
        for phrase in ('设备还没自检完成现在设备自检完成了', '设备还没自检完成现在设备已自检完成',
                       '不要设备自检完。现在设备已自检完成', '不要设备自检完现在设备已自检完成',
                       '不要设备自检完成现在设备已自检完成', '语音识别，设备已自检完成',
                       '识别设备已自检完成', '这段我不再重复了设备已自检完成', '设备自检完成后不要重复'):
            with self.subTest(phrase=phrase):
                p = pres()
                p._merged = [dict(anchor='设备自检完成', threshold=.95, page=2, click=0)]
                self.assertTrue(p.handle_text(phrase)[0])

    def test_recognize_before_an_anchor_is_an_affirmative_verb(self):
        for final in (False, True):
            p = pres()
            p._merged = [dict(anchor='手语方言', page=2, click=0)]
            utterance = '那么如何让模型识别手语方言呢'
            result = p.handle_text(utterance)[1] if final else p.handle_live_text(utterance)
            self.assertEqual(result['page'], 2)

    def test_weaker_or_expired_near_result_starts_a_new_pair(self):
        for gap, first, second in ((1, '设备自己完成', '自检完成'),
                                   (16, '自检完成', '设备自己完成')):
            with self.subTest(gap=gap):
                p = pres()
                p._merged = [dict(anchor='设备自检完成', threshold=.85, page=2, click=0)]
                with patch('app.managers.presentation_manager.time.time', return_value=100):
                    self.assertFalse(p.handle_text(first)[0])
                with patch('app.managers.presentation_manager.time.time', return_value=100+gap):
                    self.assertFalse(p.handle_text(second)[0])
                    self.assertTrue(p.handle_text(second)[1]['auto_confirmed'])

    def test_near_evidence_ends_at_pause_or_script_revision(self):
        for action in ('pause', 'save', 'advance'):
            with self.subTest(action=action):
                p = pres()
                seg = dict(anchor='设备自检完成', threshold=.85, page=2, click=0)
                p._merged = [seg]
                self.assertFalse(p.handle_text('自检完成')[0])
                if action == 'pause':
                    p.set_voice_paused(True)
                    p.set_voice_paused(False)
                elif action == 'advance':
                    p.on_manual_jump(2)
                else:
                    with patch('app.storage.save_presentation_segments', return_value=(True, 'ok')):
                        self.assertTrue(p.save_script([seg])[0])
                    p._merged = [seg]
                    self.assertIsNone(p.confirm_near_miss(commit=False))
                self.assertFalse(p.handle_text('自检完成')[0])
                self.assertTrue(p.handle_text('自检完成')[1]['auto_confirmed'])

    def test_out_of_window_exact_match_cannot_confirm_a_nearby_partial(self):
        p = pres()
        p._merged = [dict(anchor='设备自检完成', threshold=.85, page=2, click=0),
                     dict(anchor='自检完成', page=4, click=0)]
        self.assertFalse(p.handle_text('设备自检')[0])
        self.assertFalse(p.handle_text('自检完成')[0])
        self.assertFalse(p.handle_text('设备自检')[0])
        self.assertTrue(p.handle_text('设备自检')[1]['auto_confirmed'])

    def test_manual_intervention_breaks_near_evidence_even_on_the_same_page(self):
        for target in (1, None):
            with self.subTest(target=target):
                p = pres()
                p._merged = [dict(anchor='设备自检完成', threshold=.85, page=2, click=0)]
                self.assertFalse(p.handle_text('自检完成')[0])
                hit, pending = p.handle_text('自检完成', commit=False)
                self.assertTrue(hit and p.can_commit_hit(0, pending))

                def read_current_page(**_):
                    self.assertFalse(p.can_commit_hit(0, pending))
                    self.assertFalse(p.handle_text('自检完成')[0])
                    return (1, 0)

                p._actual_state = read_current_page
                with patch('app.managers.presentation_manager.time.monotonic', return_value=100):
                    p.on_manual_jump(target)
                    if target is None:
                        self.assertTrue(p._manual_reobserve_pending)
                        self.assertFalse(p.handle_text('无关识别结果')[0])
                with patch('app.managers.presentation_manager.time.monotonic', return_value=103):
                    self.assertFalse(p.can_commit_hit(0, pending))
                    self.assertEqual(p.confirm_near_miss(commit=False)['page'], 2)
                    self.assertFalse(p.handle_text('自检完成')[0])
                    self.assertTrue(p.handle_text('自检完成')[1]['auto_confirmed'])

    def test_new_page_observation_invalidates_pending_auto_confirmation(self):
        p = pres()
        p._merged = [dict(anchor='设备自检完成', threshold=.85, page=2, click=1)]
        self.assertFalse(p.handle_text('自检完成')[0])
        hit, pending = p.handle_text('自检完成', commit=False)
        self.assertTrue(hit and p.can_commit_hit(0, pending))
        p.sync_from_observation(dict(connected=True, page=2, obs_seq=1))
        self.assertFalse(p.can_commit_hit(0, pending))
        self.assertFalse(p.handle_text('自检完成')[0])

    def test_manual_sync_clears_old_hint_before_reading_the_replacement_script(self):
        p = pres()
        p._merged = [dict(anchor='设备自检完成', threshold=.85, page=2, click=0)]
        self.assertFalse(p.handle_text('自检完成')[0])
        self.assertEqual(p.confirm_near_miss(commit=False)['page'], 2)

        def read_replacement():
            self.assertIsNone(p.confirm_near_miss(commit=False))
            return [dict(anchor='另一个全新环节', page=3, click=0)]

        with patch('app.storage.get_presentation_segments', side_effect=read_replacement):
            self.assertTrue(p.manual_sync()[0])
        self.assertIsNone(p.confirm_near_miss(commit=False))

    def test_delayed_near_result_cannot_overwrite_a_newer_final_or_rewind(self):
        from app.managers import presentation_manager as module
        score = module._match_scores
        for event in ('unrelated', 'rewind'):
            with self.subTest(event=event):
                p = pres()
                p._deck_page = 18
                p._merged = [dict(anchor='设备自检完成', threshold=.85, page=19, click=0)]
                self.assertFalse(p.handle_text('自检完成')[0])

                def score_and_interrupt(text, anchor):
                    if text == '自检完成':
                        if event == 'rewind':
                            p.on_manual_jump(17)
                        else:
                            p.handle_text('今天介绍机器视觉算法')
                    return score(text, anchor)

                with patch.object(module, '_match_scores', side_effect=score_and_interrupt):
                    self.assertFalse(p.handle_text('自检完成')[0])
                self.assertFalse(p.handle_text('自检完成')[0])

    def test_repeated_four_character_near_sound_stays_manual(self):
        p = pres()
        p._merged = [dict(anchor='自检完成', threshold=.65, page=2, click=0)]
        self.assertFalse(p.handle_text('自己完成')[0])
        self.assertFalse(p.handle_text('自己完成')[0])
        self.assertEqual(p.confirm_near_miss()['page'], 2)

    def test_remote_rewind_replays_opening_and_ignores_stale_receipts(self):
        p = pres()
        p._merged = [dict(anchor=anchor, page=page, click=0, username='全栈')
                     for anchor, page in (('专注手语翻译', 2), ('开始工作', 3))]

        def observation(page, seq):
            return dict(connected=True, backend='native', deck_id='demo', connection_epoch=1,
                        page=page, step=0, obs_seq=seq)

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
