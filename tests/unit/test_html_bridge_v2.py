"""Bridge v2 lifecycle and access-boundary regressions; no hardware required."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api import routes
from app.control_access import AccessPolicy, ControlAccessMiddleware
from app.managers.html_ppt_manager import HtmlPptManager
from app.managers.presentation_router import PresentationRouter


class BridgeManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = HtmlPptManager(ack_timeout_s=0.02)
        self.sent = []
        self.ack = dict(type='ack', ok=True, deck_id='deck', page=3, step=2,
                        total_pages=5, state_seq=3)
        manager = self.manager

        class Socket:
            async def send_json(inner, payload):
                self.sent.append(payload)
                if self.ack is not None:
                    manager.on_message(dict(self.ack, action_id=payload['action_id']))

        self.ws = Socket()
        self.manager.attach(self.ws)
        self.manager.on_status(dict(type='hello', deck_id='deck', page=1, state_seq=1))

    async def command(self, **kwargs):
        return await asyncio.to_thread(self.manager.execute_command, 'goto', page=3, click=2, **kwargs)

    async def test_success_ack_and_tuple_wrappers(self):
        result = await self.command()
        self.assertEqual((result['ok'], result['status']), (True, 'completed'))
        self.assertEqual(result['page'], 3)
        status = self.manager.get_status()
        self.assertEqual((status['page'], status['step'], status['state_seq']), (3, 2, 3))
        self.assertEqual(status['last_ack']['action_id'], result['action_id'])
        status['last_ack']['page'] = 999
        self.assertEqual(self.manager.get_status()['last_ack']['page'], 3)
        for method in (self.manager.next_step, self.manager.prev_step):
            self.assertTrue((await asyncio.to_thread(method))[0])
        self.assertTrue((await asyncio.to_thread(self.manager.goto_state, 3, 2))[0])
        self.assertFalse(self.manager.goto_state(0)[0])
        self.assertFalse(self.manager.goto_state('bad')[0])
        self.assertEqual(len(self.manager._pending_acks), 0)

    async def test_failed_ack_and_missing_ack_never_succeed(self):
        self.ack.update(ok=False, reason='execution_failed')
        result = await self.command()
        self.assertEqual((result['ok'], result['status'], result['reason']),
                         (False, 'failed', 'execution_failed'))
        self.assertFalse((await asyncio.to_thread(self.manager.next_step))[0])
        self.ack = None
        result = await self.command()
        self.assertEqual((result['ok'], result['status'], result['reason']),
                         (False, 'unknown', 'ack_timeout'))
        self.assertFalse((await asyncio.to_thread(self.manager.goto_state, 2))[0])
        self.assertFalse(self.manager._pending_acks)

    async def test_disconnect_and_reconnect_wake_waiters_without_ack_timeout(self):
        self.manager._ack_timeout_s = 60
        self.ack = None
        for reconnect in (False, True):
            self.manager.attach(self.ws)
            sent = asyncio.Event()

            async def send(payload):
                sent.set()

            self.ws.send_json = send
            task = asyncio.create_task(self.command())
            await asyncio.wait_for(sent.wait(), 1)
            if reconnect:
                replacement = Mock()
                self.manager.attach(replacement)
                self.manager.detach(self.ws)
                self.assertTrue(self.manager.connected)
            else:
                self.manager.detach(self.ws)
                self.assertFalse(self.manager.connected)
            result = await asyncio.wait_for(task, 1)
            self.assertEqual(result['status'], 'unknown')
            self.assertEqual(result['reason'], 'bridge_reconnected' if reconnect else 'bridge_disconnected')
            self.assertFalse(self.manager._pending_acks)
            self.assertIsNone(self.manager.get_status()['deck_id'])

    async def test_deck_binding_checks_before_send_and_ack(self):
        self.assertEqual(self.manager.bind_deck(' other '), 'other')
        result = await self.command()
        self.assertEqual(result['reason'], 'deck_mismatch')
        self.assertFalse(self.sent)
        self.manager.bind_deck('deck')
        self.ack['deck_id'] = 'wrong'
        result = await self.command()
        self.assertEqual((result['status'], result['reason']), ('failed', 'deck_mismatch'))
        self.assertEqual(self.sent[-1]['expected_deck_id'], 'deck')
        self.assertIsNone(self.manager.bind_deck(' '))
        self.assertIsNone(self.manager.bound_deck_id)
        self.assertIsNone(self.manager.bind_deck(None))

    async def test_state_sequence_ignores_older_state_but_delivers_ack(self):
        self.manager.on_message(dict(type='status', page=8, state_seq=10, deck_id='deck'))
        self.manager.on_status(dict(page=1, state_seq=9, deck_id='old'))
        self.assertEqual(self.manager.get_status()['page'], 8)
        result = await self.command()  # ACK seq=3 is older, but action outcome is still delivered.
        self.assertTrue(result['ok'])
        self.assertEqual(self.manager.get_status()['state_seq'], 10)
        self.assertEqual(self.manager.get_status()['page'], 8)
        self.manager.on_status(dict(page=7, state_seq=True))
        self.assertEqual(self.manager.get_status()['state_seq'], 10)
        self.assertEqual(self.manager.get_status()['page'], 7)
        self.manager.on_status(dict(page=9))  # Legacy status remains supported.
        self.assertEqual(self.manager.get_status()['page'], 9)
        self.assertEqual(self.manager.get_status()['state_seq'], 10)

    async def test_disconnected_and_send_failure(self):
        async def fail(payload):
            raise RuntimeError('transport failed')
        self.ws.send_json = fail
        result = await self.command()
        self.assertEqual((result['ok'], result['status']), (False, 'unknown'))
        self.assertFalse(self.manager._pending_acks)
        self.manager.detach(self.ws)
        self.assertEqual((await self.command())['reason'], 'bridge_disconnected')


class BridgeAccessTests(unittest.TestCase):
    def setUp(self):
        self.policy = AccessPolicy(['http://testserver'])
        self.token = 't' * 40
        self.policy.initialize(self.token)
        self.manager = HtmlPptManager(ack_timeout_s=0.1)
        self.manager.attach = Mock(wraps=self.manager.attach)
        self.router = PresentationRouter(Mock(), self.manager)
        self.router.select('html')
        app = FastAPI()
        app.include_router(routes.router)

        @app.websocket('/ws/test')
        async def other(ws: WebSocket):
            await ws.accept()
            await ws.close()

        app.add_middleware(ControlAccessMiddleware, policy=self.policy)
        self.managers_patch = patch.dict(routes._managers, {
            'html_ppt': self.manager, 'presentation_router': self.router,
        }, clear=True)
        self.managers_patch.start()
        self.addCleanup(self.managers_patch.stop)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.foreign = {'Origin': 'https://foreign.example'}

    def login(self):
        response = self.client.post('/auth/session', json={'token': self.token},
                                    headers={'Origin': 'http://testserver'})
        self.assertEqual(response.status_code, 200)

    def reject_first(self, payload, path='/ws/ppt_bridge'):
        with self.client.websocket_connect(path, headers=self.foreign) as ws:
            ws.send_text(payload)
            with self.assertRaises(WebSocketDisconnect) as caught:
                ws.receive_json()
            self.assertEqual(caught.exception.code, 4401)
        self.manager.attach.assert_not_called()

    def test_same_origin_cookie_preauthenticates_and_attaches(self):
        self.login()
        with self.client.websocket_connect('/ws/ppt_bridge', headers={'Origin': 'http://testserver'}) as ws:
            ws.send_json({'type': 'auth'})
            self.assertEqual(ws.receive_json(), {'type': 'auth_ok'})
            self.manager.attach.assert_called_once()

    def test_foreign_cookie_wrong_token_query_and_invalid_payload_rejected(self):
        import json
        self.login()
        for data in ({'type': 'status', 'page': 1}, {'type': 'auth', 'token': 'wrong'},
                     [], {'type': 'auth', 'token': 123}):
            self.reject_first(json.dumps(data))
        self.reject_first('{malformed')
        self.reject_first('x' * 4097)
        self.reject_first(json.dumps({'type': 'hello'}), '/ws/ppt_bridge?token=' + self.token)

    def test_no_first_frame_times_out(self):
        with patch.object(routes, 'BRIDGE_AUTH_TIMEOUT_S', 0.01):
            with self.client.websocket_connect('/ws/ppt_bridge') as ws:
                with self.assertRaises(WebSocketDisconnect) as caught:
                    ws.receive_json()
                self.assertEqual(caught.exception.code, 4401)
        self.manager.attach.assert_not_called()

    def test_immediate_disconnect_before_first_frame_never_attaches(self):
        with self.client.websocket_connect('/ws/ppt_bridge') as ws:
            ws.close()
        self.manager.attach.assert_not_called()

    def test_cross_origin_first_frame_auth_and_http_goto_ack_end_to_end(self):
        with self.client.websocket_connect('/ws/ppt_bridge', headers=self.foreign) as ws:
            ws.send_json({'type': 'auth', 'token': self.token})
            self.assertEqual(ws.receive_json(), {'type': 'auth_ok'})
            ws.send_json({'type': 'hello', 'deck_id': 'deck', 'page': 1, 'state_seq': 1})
            # A round trip serializes hello processing before the HTTP command.
            ws.send_json({'type': 'auth'})
            ws.receive_json()
            self.assertEqual(self.manager.get_status()['deck_id'], 'deck')
            headers = {'Authorization': 'Bearer ' + self.token}
            with patch.object(routes, 'invalidate_cache') as invalidated:
                response = self.client.post('/api/html_ppt/bind_deck', json={'deck_id': ' deck '}, headers=headers)
                self.assertEqual(response.json(), {'status': 'success', 'bound_deck_id': 'deck'})
                invalidated.assert_called_with('get_ppt_status', 'presentation_status')
            with ThreadPoolExecutor(max_workers=1) as pool:
                request = pool.submit(self.client.post, '/api/html_ppt/goto',
                                      json={'page': 3, 'click': 2}, headers=headers)
                command = ws.receive_json()
                self.assertEqual(command['expected_deck_id'], 'deck')
                self.assertTrue(command['action_id'])
                ws.send_json(dict(type='ack', action_id=command['action_id'], ok=True,
                                  deck_id='deck', page=3, step=2, state_seq=2))
                response = request.result(timeout=2)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['status'], 'success')
            self.assertEqual(self.manager.get_status()['page'], 3)

    def test_dedicated_token_and_other_paths_remain_protected(self):
        self.assertFalse(AccessPolicy([]).verify_bridge_token(self.token))
        with self.assertRaises(ValueError):
            self.policy.set_bridge_token('short')
        dedicated = 'b' * 40
        self.policy.set_bridge_token(dedicated)
        self.assertFalse(self.policy.verify_bridge_token(self.token))
        self.assertFalse(self.policy.verify_bridge_token(None))
        with self.client.websocket_connect('/ws/ppt_bridge', headers=self.foreign) as ws:
            ws.send_json({'type': 'auth', 'token': dedicated})
            self.assertEqual(ws.receive_json(), {'type': 'auth_ok'})
        self.policy.set_bridge_token(None)
        self.assertTrue(self.policy.verify_bridge_token(self.token))
        for path in ('/ws/logs', '/ws/test'):
            for headers in ({}, dict(self.foreign, Authorization='Bearer ' + self.token)):
                with self.assertRaises(WebSocketDisconnect) as caught:
                    with self.client.websocket_connect(path, headers=headers):
                        pass
                self.assertEqual(caught.exception.code, 1008)
        self.assertEqual(self.client.post('/api/html_ppt/bind_deck', json={}).status_code, 401)
        self.assertEqual(self.client.get('/api/html_ppt/status', headers=self.foreign).status_code, 403)

    def test_first_message_mode_can_be_disabled(self):
        self.policy.allow_bridge_first_message_auth = False
        with self.assertRaises(WebSocketDisconnect) as caught:
            with self.client.websocket_connect('/ws/ppt_bridge'):
                pass
        self.assertEqual(caught.exception.code, 1008)
        self.manager.attach.assert_not_called()


if __name__ == '__main__':
    unittest.main()
