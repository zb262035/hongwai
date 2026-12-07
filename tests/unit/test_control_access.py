import unittest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from app.control_access import AccessPolicy, ControlAccessMiddleware


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.policy=AccessPolicy(['http://127.0.0.1:35889'])
        self.policy.initialize('x'*40)
        app=FastAPI()
        @app.get('/api/status')
        def status(): return {'ok':True}
        @app.post('/api/action')
        def action(): return {'executed':True}
        @app.websocket('/ws/test')
        async def ws(websocket:WebSocket):
            await websocket.accept(); await websocket.send_text('authenticated'); await websocket.close()
        app.add_middleware(ControlAccessMiddleware,policy=self.policy)
        self.client=TestClient(app)

    def login(self, **kwargs):
        kwargs.setdefault('headers', {'Origin':'http://127.0.0.1:35889'})
        return self.client.post('/auth/session',json={'token':'x'*40},**kwargs)

    def test_api_reads_and_writes_require_auth(self):
        self.assertEqual(self.client.get('/api/status').status_code,401)
        self.assertEqual(self.client.post('/api/action').status_code,401)

    def test_cookie_login_and_same_origin_action(self):
        response=self.login(headers={'Origin':'http://127.0.0.1:35889'})
        self.assertEqual(response.status_code,200)
        self.assertIn('HttpOnly',response.headers['set-cookie'])
        self.assertIn('SameSite=strict',response.headers['set-cookie'])
        self.assertEqual(self.client.post('/api/action').status_code,403)
        self.assertEqual(self.client.post('/api/action',headers={'Origin':'http://127.0.0.1:35889'}).status_code,200)

    def test_wrong_token_or_query_token_does_not_authorize(self):
        self.assertEqual(self.client.post('/auth/session',json={'token':'wrong'},headers={'Origin':'http://127.0.0.1:35889'}).status_code,401)
        self.assertEqual(self.client.get('/api/status?token='+'x'*40).status_code,401)

    def test_bearer_supported_without_browser_origin(self):
        self.assertEqual(self.client.post('/api/action',headers={'Authorization':'Bearer '+'x'*40}).status_code,200)

    def test_foreign_origin_cannot_login_or_use_cookie(self):
        headers={'Origin':'https://attacker.invalid'}
        self.assertEqual(self.login(headers=headers).status_code,403)
        self.login()
        self.assertEqual(self.client.post('/api/action',headers=headers).status_code,403)

    def test_websocket_requires_auth_and_valid_origin(self):
        for headers in [{},{'Authorization':'Bearer '+'x'*40,'Origin':'https://attacker.invalid'}]:
            with self.assertRaises(WebSocketDisconnect) as caught:
                with self.client.websocket_connect('/ws/test',headers=headers): pass
            self.assertEqual(caught.exception.code,1008)
        self.login()
        with self.client.websocket_connect('/ws/test',headers={'Origin':'http://127.0.0.1:35889'}) as ws:
            self.assertEqual(ws.receive_text(),'authenticated')

    def test_restart_invalidates_old_session_cookie(self):
        self.login(); self.policy.initialize('y'*40)
        self.assertEqual(self.client.get('/api/status').status_code,401)

    def test_login_body_bounded_and_invalid_json_rejected(self):
        self.assertEqual(self.client.post('/auth/session',content='a'*2049,headers={'Origin':'http://127.0.0.1:35889'}).status_code,413)
        self.assertEqual(self.client.post('/auth/session',json=['not-a-mapping'],headers={'Origin':'http://127.0.0.1:35889'}).status_code,401)

    def test_missing_token_fails_closed(self):
        with self.assertRaises(ValueError): self.policy.initialize(None)
        policy=AccessPolicy([])
        self.assertFalse(policy.authorized({}))


if __name__=='__main__': unittest.main()
