"""Offline integration tests for presentation arbitration and timeline commits."""
import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api import routes
from app.control import ActionProposal, ActionStatus, ControlAuthority, ControlTarget
from app.control_access import AccessPolicy, ControlAccessMiddleware
from app.managers.html_ppt_manager import HtmlPptManager
from app.managers.presentation_manager import PresentationManager
from app.managers.presentation_router import PresentationRouter


def method(name):
    tree = ast.parse(Path('app/managers/listen_manager.py').read_text(encoding='utf-8'))
    node = next(n for c in tree.body if isinstance(c, ast.ClassDef)
                for n in c.body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope = {'logger': logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<listen>', 'exec'), scope)
    return scope[name]


def listener(router):
    presentation = PresentationManager()
    presentation._active = True
    presentation._deck_page = 1
    presentation._merged = [dict(anchor='alpha', page=2, click=0, username='role')]
    presentation.commit_hit = Mock(wraps=presentation.commit_hit)
    listen = SimpleNamespace(_presentation_router=router, _presentation_manager=presentation,
                             log=Mock(), add_emit_log=Mock())
    listen._ppt_goto = lambda *args, **kwargs: method('_ppt_goto')(listen, *args, **kwargs)
    return listen


def queued(listen):
    epoch, generation, issued = listen._presentation_router.authority.capture_auto_fence(ControlTarget.PRESENTATION)
    return (listen._presentation_manager.handle_live_text('alpha', commit=False),
            dict(boot_epoch=epoch, expected_generation=generation, issued_monotonic=issued,
                 utterance_id='turn', evidence_id='live'))


class WiringTests(unittest.TestCase):
    def setUp(self):
        context = patch('app.storage.get_tv3_speaker_gate', return_value=False)
        context.start()
        self.addCleanup(context.stop)
        self.authority = ControlAuthority()
        self.native, self.html = Mock(), Mock(connected=True)
        for manager in (self.native, self.html):
            manager.get_status.return_value = dict(connected=True, page=1, step=0)
            for name in ('jump_to_page', 'goto_state', 'next_step', 'prev_step'):
                getattr(manager, name).return_value = True, 'ok'
        self.router = PresentationRouter(self.native, self.html, self.authority)
        self.router.select('native')
        self.listen = listener(self.router)
        self.policy = AccessPolicy(['http://testserver'])
        self.policy.initialize('t' * 40)
        app = FastAPI()
        app.include_router(routes.router)
        app.add_middleware(ControlAccessMiddleware, policy=self.policy)
        self.managers = dict(control_authority=self.authority, presentation_router=self.router,
                             listen=self.listen, html_ppt=self.html)
        context = patch.dict(routes._managers, self.managers, clear=True)
        context.start()
        self.addCleanup(context.stop)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = {'Authorization': 'Bearer ' + self.policy.token}

    def post(self, path, data=None):
        return self.client.post(path, json=data, headers=self.headers)

    def test_disarmed_auto_and_all_manual_routes(self):
        self.assertFalse(self.listen._ppt_goto(2)[0])
        method('_handle_live_anchor')(self.listen, queued(self.listen))
        self.native.jump_to_page.assert_not_called()
        self.listen._presentation_manager.commit_hit.assert_not_called()
        for path, data in (('/api/ppt/next_step', None), ('/api/ppt/prev_step', None),
                           ('/api/ppt/jump', {'page': 2})):
            self.assertEqual(self.post(path, data).json()['status'], 'success')
        self.router.select('html')
        for path, data in (('/api/html_ppt/goto', {'page': 2}),
                           ('/api/html_ppt/step', {'direction': 1})):
            self.assertEqual(self.post(path, data).json()['status'], 'success')
        self.assertEqual(self.authority.target_state(ControlTarget.PRESENTATION).generation, 5)
        self.assertEqual(self.router.get_status()['last_receipt']['status'], 'completed')
        self.assertFalse(self.router.get_status()['armed'])

    def test_arm_disarm_blocks_new_and_queued_anchors(self):
        self.assertTrue(self.post('/api/control/arm').json()['armed'])
        self.assertTrue(self.listen._ppt_goto(2, utterance_id='initial')[0])
        payload = queued(self.listen)
        self.native.reset_mock()
        self.assertFalse(self.post('/api/control/disarm', {'reason': 'stop'}).json()['armed'])
        method('_handle_live_anchor')(self.listen, payload)
        self.assertFalse(self.listen._ppt_goto(3)[0])
        self.native.jump_to_page.assert_not_called()
        self.listen._presentation_manager.commit_hit.assert_not_called()
        self.assertEqual(self.listen._presentation_manager._progress, -1)

    def test_manual_jump_invalidates_enqueued_fence(self):
        self.authority.arm()
        payload = queued(self.listen)
        self.assertEqual(self.post('/api/ppt/jump', {'page': 4}).status_code, 200)
        self.native.reset_mock()
        method('_handle_live_anchor')(self.listen, payload)
        self.native.jump_to_page.assert_not_called()
        self.listen._presentation_manager.commit_hit.assert_not_called()
        self.assertEqual(self.router._last_receipt.reason, 'stale_generation')

    def test_lock_is_target_specific_and_resume_restores_auto(self):
        self.post('/api/control/arm')
        state = self.post('/api/control/lock', {'target': 'presentation', 'actor': 'director'}).json()
        self.assertTrue(state['locked'])
        self.assertFalse(self.listen._ppt_goto(2)[0])
        other = self.authority.submit(ActionProposal(ControlTarget.PROGRAM, 'select', 'a'))
        self.assertEqual(other.status, ActionStatus.ACCEPTED)
        self.assertTrue(self.listen._ppt_goto(3, source='manual')[0])
        self.post('/api/control/resume', {'target': 'presentation'})
        self.assertTrue(self.listen._ppt_goto(2)[0])

    def test_control_endpoint_authentication_validation_and_missing_authority(self):
        for path in ('arm', 'disarm', 'lock', 'resume'):
            self.assertEqual(self.client.post('/api/control/' + path, json={'target': 'presentation'}).status_code, 401)
        self.assertEqual(self.client.get('/api/control/status').status_code, 401)
        self.assertEqual(self.client.get('/api/control/status', headers=self.headers).status_code, 200)
        self.assertEqual(self.post('/api/control/lock', {'target': 'invalid'}).status_code, 422)
        with patch.object(routes, 'invalidate_cache') as invalidate:
            self.post('/api/control/arm', {'reason': 'ready'})
            invalidate.assert_called_with('get_ppt_status', 'presentation_status')
        with patch.dict(routes._managers, {}, clear=True):
            self.assertEqual(self.post('/api/control/arm').status_code, 503)
            self.assertEqual(self.client.get('/api/control/status', headers=self.headers).status_code, 503)

    def test_backend_validation_and_disconnected_manual_takeover(self):
        self.router._backend = None
        self.assertFalse(self.router.execute('next')[0])
        self.assertEqual(self.authority.target_state(ControlTarget.PRESENTATION).generation, 0)
        self.router.select('native')
        self.assertFalse(self.router.execute('next', required_backend='html')[0])
        self.assertEqual(self.authority.target_state(ControlTarget.PRESENTATION).generation, 0)
        self.router.select('html')
        self.html.connected = False
        self.assertFalse(self.router.execute('next')[0])
        self.assertEqual(self.authority.target_state(ControlTarget.PRESENTATION).generation, 1)
        self.assertEqual(self.router._last_receipt.reason, 'html_disconnected')
        self.native.next_step.assert_not_called()

    def test_execution_race_is_rechecked_and_legacy_failure_is_failed(self):
        self.authority.arm()
        original = self.authority.mark_executing
        def disarm_before_execute(action_id):
            self.authority.disarm()
            return original(action_id)
        with patch.object(self.authority, 'mark_executing', side_effect=disarm_before_execute):
            self.assertFalse(self.listen._ppt_goto(2)[0])
        self.assertEqual(self.router._last_receipt.reason, 'disarmed_before_execute')
        self.native.jump_to_page.assert_not_called()
        self.native.next_step.return_value = False, 'failed'
        self.assertFalse(self.router.execute('next')[0])
        self.assertEqual(self.router._last_receipt.status, ActionStatus.FAILED)


class RealHtmlWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        context = patch('app.storage.get_tv3_speaker_gate', return_value=False)
        context.start()
        self.addCleanup(context.stop)

    async def test_ack_timeout_never_advances_timeline(self):
        html = HtmlPptManager(ack_timeout_s=0.01)
        async def send_json(payload):
            pass
        ws = SimpleNamespace(send_json=send_json)
        html.attach(ws)
        authority = ControlAuthority(armed=True)
        router = PresentationRouter(Mock(), html, authority)
        router.select('html')
        listen = listener(router)
        await asyncio.to_thread(method('_handle_live_anchor'), listen, queued(listen))
        self.assertEqual(router._last_receipt.status, ActionStatus.UNKNOWN)
        self.assertEqual(router._last_receipt.reason, 'ack_timeout')
        listen._presentation_manager.commit_hit.assert_not_called()
        self.assertEqual(listen._presentation_manager._progress, -1)
        html.detach(ws)

    async def test_ack_completion_updates_observation(self):
        html = HtmlPptManager()
        async def send_json(payload):
            html.on_message(dict(type='ack', action_id=payload['action_id'], ok=True,
                                 deck_id='deck', page=2, step=0, state_seq=1))
        html.attach(SimpleNamespace(send_json=send_json))
        authority = ControlAuthority(armed=True)
        router = PresentationRouter(Mock(), html, authority)
        router.select('html')
        self.assertTrue((await asyncio.to_thread(router.execute, 'goto', 2, source='auto'))[0])
        self.assertEqual(router._last_receipt.status, ActionStatus.COMPLETED)
        self.assertEqual(authority.target_state(ControlTarget.PRESENTATION).observed_state['page'], 2)


if __name__ == '__main__':
    unittest.main()
