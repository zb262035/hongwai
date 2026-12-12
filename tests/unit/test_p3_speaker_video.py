"""E3 persistence, authenticated configuration, immediate policy and replay gates."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import storage
from app.api import routes
from app.control import RuntimeMode
from app.control.speaker_tracker import IdentityEvidence, SpeakerTracker
from app.control.speaker_video import SpeakerVideoController
from app.control_access import AccessPolicy, ControlAccessMiddleware
from scripts.eval_speaker_video import evaluate_dataset, generate_synthetic


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        storage._close_connection()
        self.db_patch = patch.object(storage, 'DB_PATH', str(Path(self.temp.name) / 'test.db'))
        self.db_patch.start()
        storage.init_db()
        storage.add_user('alice')
        storage.add_user('bob')

    def tearDown(self):
        storage.close_all_connections()
        storage._local.conn = None
        self.db_patch.stop()
        self.temp.cleanup()


class PersistenceTests(DatabaseCase):
    def test_rename_preserves_active_video_binding(self):
        storage.upsert_speaker_video_binding('alice', 'camera-a')
        # Persistence test has no training samples; never enumerate runtime data.
        with patch('app.storage.os.listdir', return_value=[]):
            self.assertTrue(storage.rename_user('alice', 'renamed')[0])
        self.assertIsNone(storage.get_speaker_video_binding('alice'))
        binding = storage.get_speaker_video_binding('renamed')
        self.assertEqual(binding['source_id'], 'camera-a')
        self.assertTrue(binding['enabled'])

    def test_crud_and_cascade(self):
        self.assertEqual(storage.get_speaker_video_bindings(), [])
        self.assertIsNone(storage.get_speaker_video_binding('alice'))
        storage.upsert_speaker_video_binding('bob', 'b')
        row = storage.upsert_speaker_video_binding('alice', 'a')
        self.assertTrue(row['enabled'])
        self.assertTrue(row['updated_at'])
        self.assertEqual([r['username'] for r in storage.get_speaker_video_bindings()], ['alice', 'bob'])
        self.assertFalse(storage.upsert_speaker_video_binding('alice', 'a2', False)['enabled'])
        storage.delete_user('alice')
        self.assertIsNone(storage.get_speaker_video_binding('alice'))
        self.assertTrue(storage.delete_speaker_video_binding('bob'))
        self.assertFalse(storage.delete_speaker_video_binding('bob'))

    def test_modes_and_validation(self):
        self.assertEqual(storage.get_auto_video_mode(), 'off')
        for mode in ('shadow', 'live', 'off'):
            self.assertEqual(storage.set_auto_video_mode(mode), mode)
            self.assertEqual(storage.get_auto_video_mode(), mode)
        with self.assertRaises(ValueError): storage.set_auto_video_mode('auto')
        storage.set_setting('auto_video_mode', 'corrupt')
        self.assertEqual(storage.get_auto_video_mode(), 'off')
        for source in ('', '  ', 'a\nb', 'a\x00b', 'a\x7fb'):
            with self.assertRaises(ValueError): storage.upsert_speaker_video_binding('alice', source)
        with self.assertRaises(ValueError): storage.upsert_speaker_video_binding('missing', 'a')


class RouteTests(DatabaseCase):
    def test_binding_routes_invalidate_shared_match_cache_immediately(self):
        from unittest.mock import Mock
        from app.managers.ppt_manager import PPTManager, match_ppt_prompt_from_storage, invalidate_ppt_binding_cache
        app = FastAPI()
        app.include_router(routes.router)
        try:
            for ppt in (PPTManager(), None):
                invalidate_ppt_binding_cache()
                with patch.dict(routes._managers, {'ppt': ppt, 'listen': Mock()}, clear=True), TestClient(app) as client:
                    self.assertEqual(match_ppt_prompt_from_storage('alice', 'opening'), (None, None, None))
                    self.assertEqual(client.post('/api/add_ppt_binding', json={'username':'alice', 'prompt':'opening', 'page_number':3, 'click':2}).status_code, 200)
                    self.assertEqual(match_ppt_prompt_from_storage('alice', 'opening'), ('opening', 3, 2))
                    if ppt:
                        self.assertEqual(ppt.match_ppt_prompt('alice', 'opening'), ('opening', 3, 2))
                    self.assertEqual(client.post('/api/delete_ppt_binding', json={'username':'alice', 'prompt':'opening'}).status_code, 200)
                    self.assertEqual(match_ppt_prompt_from_storage('alice', 'opening'), (None, None, None))
        finally:
            invalidate_ppt_binding_cache()

    def test_authenticated_crud_in_both_modes(self):
        saved = dict(routes._managers)
        app = FastAPI()
        app.include_router(routes.router)
        policy = AccessPolicy([])
        policy.initialize('t' * 40)
        app.add_middleware(ControlAccessMiddleware, policy=policy)
        try:
            with TestClient(app) as client:
                headers = {'Authorization': 'Bearer ' + 't' * 40}
                for mode in (RuntimeMode.STANDALONE, RuntimeMode.STACK):
                    routes.set_managers(*([None] * 7), runtime_mode=mode, speaker_tracker=SpeakerTracker())
                    routes.invalidate_cache('get_speaker_video_bindings')
                    for method, path, body in (
                        ('GET', '/api/speaker_video/bindings', None),
                        ('PUT', '/api/speaker_video/bindings/alice', {'source_id': 'a'}),
                        ('DELETE', '/api/speaker_video/bindings/alice', None),
                        ('PUT', '/api/speaker_video/mode', {'mode': 'shadow'})):
                        self.assertEqual(client.request(method, path, json=body).status_code, 401)
                    result = client.put('/api/speaker_video/bindings/alice', json={'source_id': 'a', 'enabled': True}, headers=headers)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()['source_id'], 'a')
                    result = client.get('/api/speaker_video/bindings', headers=headers).json()
                    self.assertEqual(len(result['bindings']), 1)
                    self.assertIsNotNone(result['tracker'])
                    self.assertEqual(client.put('/api/speaker_video/mode', json={'mode': 'live'}, headers=headers).json(), {'mode': 'live'})
                    self.assertEqual(client.get('/api/speaker_video/bindings', headers=headers).json()['mode'], 'live')
                    self.assertEqual(client.put('/api/speaker_video/mode', json={'mode': 'bad'}, headers=headers).status_code, 400)
                    self.assertEqual(client.put('/api/speaker_video/bindings/missing', json={'source_id': 'a'}, headers=headers).status_code, 400)
                    for method in ('PUT', 'DELETE'):
                        self.assertIn(client.request(method, '/api/speaker_video/bindings/..%5Cescape', json={'source_id': 'a'}, headers=headers).status_code, (400, 404))
                    self.assertTrue(client.delete('/api/speaker_video/bindings/alice', headers=headers).json()['deleted'])
        finally:
            routes._managers.clear()
            routes._managers.update(saved)
            routes.invalidate_cache('get_speaker_video_bindings')


class Director:
    def __init__(self):
        self.status = 'rejected'
        self.reason = 'disarmed'
        self.calls = []
        self.fences = 0

    def fetch_fence(self, ttl_ms):
        self.fences += 1
        return {'boot_epoch': 'boot', 'recognition_session_id': 'session',
                'fence_id': f'fence-{self.fences}', 'target_generations': {'program': self.fences}}

    def submit_proposal(self, proposal):
        self.calls.append(proposal)
        return {'status': self.status, 'reason': self.reason}


class PolicyTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.now = 10.0
        self.tracker = SpeakerTracker(confirm_hits=1, hold_s=0, clock=lambda: self.now)
        self.evidence = IdentityEvidence('clip', 9.0, 9.8, 'alice', .9, .2)
        self.decision = self.tracker.ingest(self.evidence)
        self.director = Director()
        self.fence = self.director.fetch_fence(5000)
        self.log = Path(self.temp.name) / 'logs/audit.jsonl'
        self.controller = SpeakerVideoController(self.director, self.log, clock=lambda: self.now)
        storage.upsert_speaker_video_binding('alice', 'a')
        storage.upsert_speaker_video_binding('bob', 'b')

    def test_fresh_maintained_after_shadow_and_binding_change(self):
        storage.set_auto_video_mode('shadow')
        self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)
        self.assertEqual(self.director.calls, [])
        storage.set_auto_video_mode('live')
        self.director.status = 'completed'
        for index, source in enumerate(('a', 'a', 'new-camera')):
            storage.upsert_speaker_video_binding('alice', source)
            evidence = replace(self.evidence, audio_id=f'fresh-{index}')
            decision = self.tracker.ingest(evidence)
            self.assertTrue(decision.accepted_for_tracking)
            self.assertFalse(decision.switched)
            result = self.controller.handle_decision(evidence, decision, frozen_fence=self.fence)
            self.assertEqual(result['action'], 'noop' if index == 1 else 'completed')
            duplicate = self.tracker.ingest(evidence)
            self.assertFalse(duplicate.accepted_for_tracking)
            self.assertEqual(self.controller.handle_decision(evidence, duplicate, frozen_fence=self.fence)['action'], 'noop')
        self.assertEqual(len(self.director.calls), 2)

    def test_manual_cut_invalidates_same_speaker_and_stale_receipt(self):
        storage.set_auto_video_mode('live')
        c = self.controller
        first = self.fence
        second = self.director.fetch_fence(5000)
        c.observe_fence(first)
        def late(_):
            c.observe_fence(second)
            return {'status': 'completed'}
        self.director.submit_proposal = late
        c.handle_decision(self.evidence, self.decision, frozen_fence=first)
        self.assertIsNone(c._applied_speaker)
        fresh = replace(self.evidence, audio_id='new')
        maintained = self.tracker.ingest(fresh)
        self.assertFalse(maintained.switched)
        self.assertEqual(c.handle_decision(fresh, maintained, frozen_fence=first)['reason'], 'stale_generation')
        self.assertEqual(c.handle_decision(fresh, maintained, frozen_fence=second)['action'], 'completed')
        self.assertEqual(c.handle_decision(fresh, maintained, frozen_fence=second)['action'], 'noop')
        third = self.director.fetch_fence(5000)
        c.observe_fence(third)
        self.director.submit_proposal = lambda _: {'status': 'completed'}
        self.assertEqual(c.handle_decision(fresh, maintained, frozen_fence=third)['action'], 'completed')

    def test_prompt_debounce_is_scoped_to_current_program_and_boot(self):
        storage.set_auto_video_mode('live')
        self.director.status = 'completed'
        c = self.controller
        def hit(fence):
            return c.trigger_prompt_switch('alice', '看大屏幕', audio_id='a',
                ended_at=self.now, frozen_fence=fence)['action']
        c.observe_fence(self.fence)
        self.assertEqual(hit(self.fence), 'completed')
        self.assertEqual(hit(self.fence), 'debounced')
        second = self.director.fetch_fence(5000)
        c.observe_fence(second)
        self.assertEqual(hit(self.fence), 'rejected')
        self.assertEqual(hit(second), 'completed')
        restart = dict(second, boot_epoch='new')
        c.observe_fence(restart)
        self.assertEqual(hit(restart), 'completed')
        self.assertEqual(len(self.director.calls), 3)

    def test_off(self):
        self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence),
                         {'mode': 'off', 'action': 'ignored', 'reason': 'mode_off'})
        self.assertFalse(self.log.exists())
        self.assertEqual(self.director.calls, [])

    def test_shadow_exact_record(self):
        storage.set_auto_video_mode('shadow')
        self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)
        lines = self.log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertTrue(record.pop('ts'))
        self.assertEqual(record, {'mode': 'shadow', 'evidence_id': self.decision.evidence_id,
            'audio_id': 'clip', 'speaker': 'alice', 'previous_speaker': None, 'source_id': 'a',
            'top1_score': .9, 'top2_score': .2, 'margin': self.evidence.effective_margin,
            'latency_ms': 200.0, 'would_switch': True, 'reason': 'confirmed_initial'})
        self.assertEqual(self.director.calls, [])

    def test_unbound_disabled_noop_and_unavailable(self):
        for mode in ('shadow', 'live'):
            storage.set_auto_video_mode(mode)
            storage.upsert_speaker_video_binding('alice', 'a', False)
            self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['reason'], 'unbound_or_disabled')
            storage.delete_speaker_video_binding('alice')
            self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['action'], 'noop')
        self.assertFalse(self.log.exists())
        self.assertEqual(self.director.calls, [])
        storage.upsert_speaker_video_binding('alice', 'a')
        self.controller.director_client = None
        self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['reason'], 'director_unavailable')

    def test_rejections_discarded_no_replay(self):
        storage.set_auto_video_mode('live')
        for reason in ('disarmed', 'locked'):
            with self.subTest(reason=reason):
                self.director.reason = reason
                self.director.status = 'rejected'
                count = len(self.director.calls)
                self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['action'], 'rejected')
                proposal = self.director.calls[-1]
                self.assertEqual((proposal['target'], proposal['source'], proposal['action_kind']), ('program', 'auto', 'select_source'))
                self.assertEqual(proposal['desired_state'], {'source_id': 'a'})
                self.assertEqual(proposal['capture_age_ms'], 200)
                self.assertEqual(proposal['fence_id'], f'fence-{self.director.fences}')
                self.director.status = 'completed'
                maintained = self.tracker.ingest(replace(self.evidence, audio_id=f'maintained-{reason}'))
                self.assertFalse(maintained.switched)
                self.assertEqual(self.controller.handle_decision(replace(self.evidence, audio_id=f'maintained-{reason}'), maintained, frozen_fence=self.fence)['action'], 'completed')
                self.assertEqual(len(self.director.calls), count + 2)
        fresh = replace(self.evidence, audio_id='fresh-bob', candidate_user='bob')
        decision = self.tracker.ingest(fresh)
        self.assertTrue(decision.switched)
        self.assertEqual(self.controller.handle_decision(fresh, decision, frozen_fence=self.fence)['action'], 'completed')
        self.assertEqual(self.director.calls[-1]['desired_state'], {'source_id': 'b'})
        self.assertEqual(self.director.fences, 1)
        self.assertFalse(self.log.exists())

    def test_failure_statuses_and_transport_fail_closed(self):
        storage.set_auto_video_mode('live')
        for status in ('failed', 'unknown', 'completed', 'executing'):
            self.director.status = status
            result = self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)
            self.assertEqual(result['action'], 'unknown' if status == 'executing' else status)
        with patch.object(self.director, 'submit_proposal', side_effect=RuntimeError('secret')):
            result = self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)
            self.assertEqual(result['action'], 'director_unreachable')
            self.assertNotIn('secret', str(result))


    def test_disarm_rearm_and_manual_switch_reject_frozen_generation(self):
        from app.control import ControlAuthority, ActionProposal, ActionSource, ControlTarget
        from unittest.mock import Mock
        authority = ControlAuthority(armed=True, strict_fencing=True)
        authority.rotate_recognition_session()
        fence = authority.issue_fence(5000)
        frozen = dict(boot_epoch=fence.boot_epoch, recognition_session_id=fence.recognition_session_id,
                      fence_id=fence.fence_id, target_generations=dict(fence.target_generations))
        def submit(p):
            allowed = {k: p[k] for k in ('request_id', 'action_kind', 'desired_state', 'utterance_id', 'evidence_id', 'ttl_ms', 'capture_age_ms', 'boot_epoch', 'recognition_session_id', 'fence_id', 'expected_generation')}
            receipt = authority.submit(ActionProposal(target=ControlTarget.PROGRAM, source=ActionSource.AUTO, **allowed))
            return {'status': receipt.status.value}
        client = Mock()
        client.submit_proposal.side_effect = submit
        controller = SpeakerVideoController(client, self.log, clock=lambda:self.now)
        storage.set_auto_video_mode('live')
        authority.disarm()
        authority.arm()
        self.assertEqual(controller.handle_decision(self.evidence, self.decision, frozen_fence=frozen)['action'], 'rejected')
        fresh = authority.issue_fence(5000)
        frozen.update(fence_id=fresh.fence_id, target_generations=dict(fresh.target_generations))
        authority.submit(ActionProposal(target=ControlTarget.PROGRAM, source=ActionSource.MANUAL, request_id='manual', action_kind='select_source', desired_state={'source_id':'manual'}))
        self.assertEqual(controller.handle_decision(self.evidence, self.decision, frozen_fence=frozen)['action'], 'rejected')
        client.fetch_fence.assert_not_called()

    def test_missing_stale_and_old_generation_never_refresh(self):
        storage.set_auto_video_mode('live')
        with patch.object(self.director, 'fetch_fence', side_effect=AssertionError('must not fetch')) as fetch:
            for fence in (None, {}, {**self.fence, 'fence_id': ''}):
                self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=fence)['reason'], 'missing_frozen_fence')
            self.assertEqual(self.director.calls, [])
            self.now = 20
            self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['reason'], 'stale_capture_age')
            self.assertEqual(self.director.calls, [])
            self.now = 10
            self.director.reason = 'stale_generation'
            self.assertEqual(self.controller.handle_decision(self.evidence, self.decision, frozen_fence=self.fence)['action'], 'rejected')
            self.assertEqual(self.director.calls[-1]['expected_generation'], 1)
            fetch.assert_not_called()


class EvaluatorTests(unittest.TestCase):
    def test_real_zero_target_is_insufficient(self):
        records = generate_synthetic(500)
        for row in records:
            row.update(corpus_kind='real', ground_truth_speaker=None, candidate_user=None)
        report = evaluate_dataset(records, {'alice': 'a', 'bob': 'b'})
        self.assertFalse(report['field_gate_satisfied'])
        for reason in ('target_clips_below_100', 'turns_below_10', 'switches_below_10'):
            self.assertIn(reason, report['insufficient_evidence_reasons'])

    def test_real_balanced_and_high_miss(self):
        records = generate_synthetic(500)
        for row in records: row['corpus_kind'] = 'real'
        bindings = {'alice': 'a', 'bob': 'b'}
        report = evaluate_dataset(records, bindings)
        self.assertTrue(report['field_gate_satisfied'], report)
        self.assertEqual(report['insufficient_evidence_reasons'], [])
        # Only the first turn can confirm; all other turns miss despite fast first latency.
        for row in records[17:]: row['candidate_user'] = None
        report = evaluate_dataset(records, bindings)
        self.assertGreater(report['miss_rate'], .05)
        self.assertLessEqual(report['switch_latency_p95_ms'], 2000)
        self.assertFalse(report['thresholds_passed'])
        self.assertFalse(report['field_gate_satisfied'])
        self.assertIn('miss_rate_exceeded', report['insufficient_evidence_reasons'])

    def test_500_synthetic_clips(self):
        report = evaluate_dataset(generate_synthetic(500), {'alice': 'a', 'bob': 'b'})
        self.assertEqual(report['total_clips'], 500)
        self.assertTrue(report['thresholds_passed'])
        self.assertEqual(report['non_target_switches'], 0)
        self.assertLessEqual(report['identity_error_rate'], .005)
        self.assertLessEqual(report['switch_latency_p95_ms'], 2000)
        self.assertEqual(report['miss_rate'], 0)
        self.assertGreater(report['switches_total'], 1)
        self.assertEqual(report['corpus_kind'], 'synthetic')
        self.assertFalse(report['field_gate_satisfied'])

    def test_wrong_switches_misses_and_corpus_labels(self):
        records = generate_synthetic(2)
        records[0]['ground_truth_speaker'] = None
        records[1]['ground_truth_speaker'] = None
        report = evaluate_dataset(records, {'alice': 'a'})
        self.assertEqual(report['non_target_switches'], 1)
        self.assertEqual(report['identity_error_rate'], 1)
        self.assertEqual(report['false_switch_rate'], .5)
        self.assertFalse(report['thresholds_passed'])
        records = generate_synthetic(2)
        for row in records: row['candidate_user'] = None
        report = evaluate_dataset(records, {'alice': 'a'})
        self.assertEqual(report['miss_rate'], 1)
        self.assertFalse(report['thresholds_passed'])
        records = generate_synthetic(500)
        records[0]['corpus_kind'] = 'real'
        self.assertEqual(evaluate_dataset(records, {'alice': 'a', 'bob': 'b'})['corpus_kind'], 'mixed')
        self.assertFalse(evaluate_dataset(records, {'alice': 'a', 'bob': 'b'})['field_gate_satisfied'])


if __name__ == '__main__': unittest.main()
