"""Offline session, wire-protocol and revocation regressions. No real devices."""
import asyncio
from collections import Counter
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import struct
import threading
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.control_access import AccessPolicy, ControlAccessMiddleware, SessionRegistry, utc_now
from app.control.director_operator_proxy import (
    DirectorOperatorProxy, PANELS, ProxyError, translate_director_error, validate_write,
)
from app.api.director_routes import router, _accepts_gzip


ORIGIN = 'http://127.0.0.1:35889'
CONTROL = 'control-' + 'c'*40
OPERATOR = 'operator-' + 'o'*40
DIRECTOR_COOKIE = 'd'*64
COOKIE_NAME = 'hongwai_next_session'


def bmp(width=2, height=2):
    pixels = bytes(((width*24+31)//32)*4*height)
    return (b'BM' + struct.pack('<IHHI', 54+len(pixels), 0, 0, 54)
            + struct.pack('<IiiHHIIiiII', 40, width, height, 1, 24, 0,
                          len(pixels), 0, 0, 0, 0) + pixels)


class Upstream:
    """Real loopback transport with observable requests and configurable replies."""
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.reply = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_):
                pass

            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                body = json.loads(raw) if raw else {}
                with owner.lock:
                    owner.calls.append((self.command, self.path, dict(self.headers), body))
                if owner.reply:
                    status, headers, data = owner.reply(self.command, self.path, body)
                elif self.path == '/auth/session':
                    if body.get('token') == OPERATOR:
                        status, headers, data = 204, {'Set-Cookie': 'hongwai_director_session='+DIRECTOR_COOKIE+'; HttpOnly'}, b''
                    else:
                        status, headers, data = 401, {}, b'{}'
                elif self.path.startswith('/api/preview/'):
                    status, headers, data = 200, {'Content-Type':'image/bmp', 'Content-Encoding':'gzip',
                                                'Set-Cookie':'never_forward=secret'}, gzip.compress(bmp())
                elif self.path.startswith(('/api/program/', '/api/presentation/')) and self.command == 'POST':
                    status, headers, data = 200, {}, dict(action_id='action-1', request_id=body.get('request_id', 'place-1'), status='completed', reason='')
                elif self.path == '/api/control/status':
                    status, headers, data = 200, {}, {'boot_epoch':'epoch-1', 'armed':False}
                else:
                    status, headers, data = 200, {}, {'ok':True}
                if not isinstance(data, bytes): data = json.dumps(data).encode()
                self.send_response(status)
                for name, value in headers.items(): self.send_header(name, value)
                if 'Content-Type' not in headers: self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Connection', 'close')
                self.end_headers()
                try: self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError): pass
                self.close_connection = True

            do_GET = do_POST = do_PUT = do_DELETE = handle_request

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:'+str(self.server.server_port)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def app_for(policy):
    app = FastAPI()
    app.state.control_access = policy
    app.add_middleware(ControlAccessMiddleware, policy=policy)
    app.include_router(router)

    @app.post('/api/voice')
    async def voice(): return {'ok':True}

    @app.get('/api/logs')
    async def logs(): return []
    return app


class OperatorHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.upstream = Upstream()

    @classmethod
    def tearDownClass(cls): cls.upstream.close()

    def setUp(self):
        self.upstream.calls.clear()
        self.upstream.reply = None
        self.policy = AccessPolicy([ORIGIN])
        self.policy.initialize(CONTROL)
        self.policy.mode = 'stack'
        self.proxy = DirectorOperatorProxy(self.upstream.url, self.policy)
        self.policy.director_proxy = self.proxy
        self.addCleanup(self.proxy.close)
        self.app = app_for(self.policy)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def login(self, client=None, *, unlock=True):
        client = client or self.client
        body = {'token':CONTROL}
        if unlock: body['operator_token'] = OPERATOR
        r = client.post('/auth/session', json=body, headers={'Origin':ORIGIN})
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def get(self, path, **kwargs):
        return self.client.get(path, headers={'Sec-Fetch-Site':'same-origin'}, **kwargs)

    def post(self, path, body=None):
        return self.client.post(path, json=body or {}, headers={'Origin':ORIGIN})

    @staticmethod
    def overlay_payload(bitmap=True):
        value=dict(enabled=True,mode='text',text='label',style=dict(preset='dark',font_size='md'),x_permille=0,y_permille=1000,width_permille=250,opacity=255,show_on_tv1=True,show_on_tv2=True)
        if bitmap: value.update(width=1,height=1,bgra_b64='AAD//w==')
        return value

    def test_update_source_cookie_origin_validation_and_forwarding(self):
        body={'alias':'Renamed','endpoint':{'host':'192.168.1.2','port':21128,'remote_display':1,'credential_ref':None}}
        path='/api/director/sources/s1'
        self.assertEqual(self.client.put(path,json=body,headers={'Origin':ORIGIN}).status_code,401)
        self.login()
        self.assertEqual(self.client.put(path,json=body,headers={'Origin':'http://evil.invalid'}).status_code,403)
        r=self.client.put(path,json=body,headers={'Origin':ORIGIN})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.upstream.calls[-1][:2],('PUT','/api/sources/s1'))
        self.assertEqual(self.upstream.calls[-1][3],body)
        for extra in ({'source_id':'other'},{'secret':'no'},{'endpoint':dict(body['endpoint'],credential_ref='__cast_passphrase__')},{'endpoint':dict(body['endpoint'],port=0)}):
            r=self.client.put(path,json=dict(body,**extra),headers={'Origin':ORIGIN})
            self.assertEqual(r.status_code,400,r.text)
        self.assertEqual(self.client.put('/api/director/sources/bad.id',json=body,headers={'Origin':ORIGIN}).status_code,400)

    def test_hotkeys_operator_only_no_cache_and_no_dynamic_proxy(self):
        base = '/api/director/hotkeys'
        device = dict(name='讲台 A', source_id='s1', allowed_ip=None)
        self.login(unlock=False)
        self.assertEqual(self.get(base).status_code, 403)
        self.assertEqual(self.post(base+'/devices', device).status_code, 403)
        self.login()
        def reply(method, path, _body):
            if (method, path) == ('POST', '/api/hotkeys/devices'):
                return 200, {}, dict(device_id='d'*32, secret='f'*64, fingerprint='e'*64, host='192.168.1.1', port=35892)
            return 200, {}, dict(devices=[], events=[])
        self.upstream.reply = reply
        result = self.post(base+'/devices', device)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.assertEqual(result.json()['data']['secret'], 'f'*64)
        self.assertEqual(self.upstream.calls[-1][:2], ('POST', '/api/hotkeys/devices'))
        self.assertEqual(self.upstream.calls[-1][3], device)
        status = self.get(base)
        self.assertEqual(status.headers['cache-control'], 'no-store')
        self.assertNotIn('secret', status.text)
        self.assertEqual(self.upstream.calls[-1][:2], ('GET', '/api/hotkeys'))
        config = dict(device, device_id='d'*32, version=1, allowed_ip='172.16.0.1',
                      bindings=[dict(id='k1', action='select_source', source_id='s2', vk=65, modifiers=3)])
        for path, body in (('listener', dict(enabled=True, bind_ip='192.168.1.1', port=35892)), ('devices', config)):
            result = self.client.put(base+'/'+path, json=body, headers={'Origin': ORIGIN})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.upstream.calls[-1][3], body)
        self.assertEqual(self.post(base+'/resume').status_code, 200)
        self.assertEqual(self.post(base+'/revoke', {'device_id': 'd'*32}).status_code, 200)
        count = len(self.upstream.calls)
        self.assertEqual(self.get(base+'?k=x').status_code, 400)
        self.assertEqual(self.post(base+'/action').status_code, 404)
        self.assertEqual(self.post(base+'/resume', dict(scope='operator')).status_code, 400)
        self.assertEqual(self.post(base+'/devices', dict(device, secret='123')).status_code, 400)
        self.assertEqual(self.client.post(base+'/devices', json=device, headers={'Origin':'https://example.com'}).status_code, 403)
        self.assertEqual(len(self.upstream.calls), count)

    def test_hotkey_bad_commands_never_leave_python(self):
        for addr in ('0.0.0.0','8.8.8.8','127.0.0.2','172.32.1.1','192.168.1.999','localhost',1,None):
            with self.assertRaises(ProxyError):
                validate_write('PUT', 'hotkeys/listener', dict(enabled=True, bind_ip=addr, port=35892))
        binding = dict(id='key1', modifiers=2, vk=65, action='step_next')
        device = dict(device_id='d'*32, name='A', source_id='s1', version=1)
        for bindings in ([binding, binding], [binding, dict(binding, id='key2')], 'bad', [None],
                         [dict(binding, vk=123)], [dict(binding, modifiers=0)], [dict(binding, vk=True)],
                         [dict(binding, action='arm')], [dict(binding, action='select_source')],
                         [dict(binding, source_id='s1')], [dict(binding, desired_state={})]):
            with self.assertRaises(ProxyError):
                validate_write('PUT','hotkeys/devices',dict(device,bindings=bindings))

    def test_cast_panel_and_passphrase_cookie_only(self):
        self.login()
        r = self.get('/api/director/overview?panels=cast')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['panels']['cast']['data'], {'ok': True})
        self.assertTrue(any(c[1] == '/api/cast/status' for c in self.upstream.calls))
        self.upstream.reply = lambda method, path, body: (200, {}, {'ok': True, **body})
        for phrase in ('CastSecret123!', '', 'a'*10, 'z'*64):
            r = self.client.put('/api/director/cast/passphrase', json={'passphrase': phrase}, headers={'Origin': ORIGIN})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn('passphrase', r.json()['data'])
            if phrase: self.assertNotIn(phrase, r.text)
            self.assertEqual(self.upstream.calls[-1][:2], ('PUT', '/api/cast/passphrase'))
            self.assertEqual(self.upstream.calls[-1][3], {'passphrase': phrase})
        self.client.cookies.clear()
        r = self.client.put('/api/director/cast/passphrase', json={'passphrase': 'CastSecret123!'},
                            headers={'Origin': ORIGIN, 'Authorization': 'Bearer '+CONTROL})
        self.assertEqual(r.status_code, 403, r.text)

    def test_cast_invalid_passphrases_and_origin(self):
        self.login()
        count = len(self.upstream.calls)
        for phrase in ('a', 'a'*9, 'a'*65, 'a'*10+' ', 'a'*10+'&', 'a'*10+'?',
                       'a'*10+'#', 'a'*10+'%', 'a'*10+chr(127), 'a'*10+'?',
                       'a'*10+'\n', None, 123, [], {}):
            with self.subTest(phrase=phrase):
                r = self.client.put('/api/director/cast/passphrase', json={'passphrase': phrase}, headers={'Origin': ORIGIN})
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(r.json()['error']['code'], 'invalid_cast_passphrase')
        for body in ({}, {'passphrase': '', 'extra': True}):
            r = self.client.put('/api/director/cast/passphrase', json=body, headers={'Origin': ORIGIN})
            self.assertEqual(r.status_code, 400)
        for headers in ({}, {'Origin': 'http://evil.invalid'}):
            r = self.client.put('/api/director/cast/passphrase', json={'passphrase': ''}, headers=headers)
            self.assertEqual(r.status_code, 403)
        self.assertEqual(len(self.upstream.calls), count)

    def test_overlay_panel_put_metadata_delete_and_cookie_only(self):
        self.login()
        r=self.get('/api/director/overview?panels=overlays')
        self.assertEqual(r.status_code,200,r.text)
        self.assertIn('overlays',r.json()['panels'])
        self.assertTrue(any(c[1]=='/api/sources/overlays' for c in self.upstream.calls))
        for body in (self.overlay_payload(),self.overlay_payload(False)):
            r=self.client.put('/api/director/sources/s1/overlay',json=body,headers={'Origin':ORIGIN})
            self.assertEqual(r.status_code,200,r.text)
            method,path,headers,forwarded=self.upstream.calls[-1]
            self.assertEqual((method,path),('PUT','/api/sources/s1/overlay'))
            self.assertEqual(forwarded,body)
            self.assertNotIn('Authorization',headers)
        r=self.client.request('DELETE','/api/director/sources/s1/overlay',json={},headers={'Origin':ORIGIN})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.upstream.calls[-1][:2],('DELETE','/api/sources/s1/overlay'))
        self.client.cookies.clear()
        for method,path in [('GET','/api/director/overview?panels=overlays'),('PUT','/api/director/sources/s1/overlay'),('DELETE','/api/director/sources/s1/overlay')]:
            r=self.client.request(method,path,json=self.overlay_payload(),headers={'Origin':ORIGIN,'Authorization':'Bearer '+CONTROL})
            self.assertEqual(r.status_code,403,r.text)

    def test_overlay_bitmap_read_roundtrip_errors_cookie_and_query(self):
        self.login();saved={}
        def reply(method,path,body):
            if method=='PUT' and path=='/api/sources/s1/overlay':
                saved.update(body);return 200,{},dict(revision=2)
            if method=='GET' and path=='/api/sources/s1/overlay/bitmap' and saved:
                return 200,{},dict(source_id='s1',width=saved['width'],height=saved['height'],bgra_b64=saved['bgra_b64'])
            return 404,{},dict(error='overlay_not_found')
        self.upstream.reply=reply
        path='/api/director/sources/s1/overlay/bitmap'
        r=self.get(path);self.assertEqual(r.status_code,404,r.text)
        self.assertEqual(r.json()['error']['code'],'overlay_not_found')
        self.assertEqual(r.json()['error']['message'],translate_director_error('overlay_not_found')['message'])
        payload=self.overlay_payload();payload['mode']='image'
        r=self.client.put('/api/director/sources/s1/overlay',json=payload,headers={'Origin':ORIGIN});self.assertEqual(r.status_code,200,r.text)
        r=self.get(path);self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json(),dict(source_id='s1',width=1,height=1,bgra_b64=payload['bgra_b64']))
        self.assertEqual(r.headers['cache-control'],'no-store')
        self.assertEqual(self.upstream.calls[-1][:2],('GET','/api/sources/s1/overlay/bitmap'))
        self.assertNotIn('Authorization',self.upstream.calls[-1][2])
        before=len(self.upstream.calls)
        for url in [path+'?extra=1','/api/director/sources/bad.id/overlay/bitmap','/api/director/sources/'+('x'*129)+'/overlay/bitmap']:
            r=self.get(url);self.assertEqual(r.status_code,400,r.text)
        self.assertEqual(len(self.upstream.calls),before)
        self.assertEqual(self.get('/api/director/sources/absent/overlay/bitmap').status_code,404)
        self.client.cookies.clear()
        r=self.client.get(path,headers={'Authorization':'Bearer '+CONTROL})
        self.assertEqual(r.status_code,403,r.text)

    def test_overlay_full_width_tall_bitmap_and_extended_style_enums(self):
        import base64
        self.login();path='/api/director/sources/s1/overlay';payload=self.overlay_payload()
        payload.update(width_permille=1000,width=100,height=600,bgra_b64=base64.b64encode(bytes(100*600*4)).decode('ascii'))
        payload['style'].update(preset='transparent',font_size='xl',font_family='kaiti',text_color='yellow',orientation='vertical')
        r=self.client.put(path,json=payload,headers={'Origin':ORIGIN});self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.upstream.calls[-1][3],payload)
        for key,values in [('preset',('dark','blue','red','orange','green','light','transparent')),('font_size',('xs','sm','md','lg','xl')),('font_family',('yahei','heiti','songti','kaiti','fangsong')),('text_color',('auto','white','black','yellow','orange','blue','red','green')),('orientation',('horizontal','vertical'))]:
            for value in values:
                body=self.overlay_payload(False);body['style'][key]=value
                validate_write('PUT','sources/s1/overlay',body)
            for bad in ('unknown',None,1):
                body=self.overlay_payload(False);body['style'][key]=bad
                r=self.client.put(path,json=body,headers={'Origin':ORIGIN});self.assertEqual(r.status_code,400,(key,bad,r.text))
        for width,height in [(110,600),(640,640),(1,641)]:
            body=payload.copy();body.update(width=width,height=height)
            self.assertEqual(self.client.put(path,json=body,headers={'Origin':ORIGIN}).status_code,400)

    def test_overlay_route_size_and_strict_validation(self):
        self.login();path='/api/director/sources/s1/overlay'
        # Whitespace lets us exercise the route body limit independently of bitmap limits.
        valid=json.dumps(self.overlay_payload()).encode()
        r=self.client.put(path,content=valid+b' '*(524288-len(valid)),headers={'Origin':ORIGIN,'Content-Type':'application/json'})
        self.assertEqual(r.status_code,200,r.text)
        r=self.client.put(path,content=valid+b' '*(524289-len(valid)),headers={'Origin':ORIGIN,'Content-Type':'application/json'})
        self.assertEqual(r.status_code,413,r.text)
        for key,value in [('unknown',1),('width',641),('height',641),('width',0),('height',0),('width_permille',1001),('opacity',50),('enabled',1),('text','x'*41),('text','a\nb'),('bgra_b64','!!!!'),('bgra_b64','AB=='),('bgra_b64','AA=='),('bgra_b64','A'*400004),('style',dict(preset='dark',font_size='md',extra=1))]:
            body=self.overlay_payload();body[key]=value
            r=self.client.put(path,json=body,headers={'Origin':ORIGIN})
            self.assertEqual(r.status_code,400,(key,r.text))
        body=self.overlay_payload(False);body['width']=1
        self.assertEqual(self.client.put(path,json=body,headers={'Origin':ORIGIN}).status_code,400)
        self.assertEqual(self.client.request('DELETE',path,json={'extra':1},headers={'Origin':ORIGIN}).status_code,400)
        self.assertEqual(self.client.put('/api/director/layout/draft',content=b' '*65537,headers={'Origin':ORIGIN,'Content-Type':'application/json'}).status_code,413)

    def test_browser_isolation_shared_tabs_lock_and_logout(self):
        self.login()
        first = self.client.cookies.get(COOKIE_NAME)
        with TestClient(self.app) as other, TestClient(self.app) as tab:
            self.login(other, unlock=False)
            self.assertNotEqual(first, other.cookies.get(COOKIE_NAME))
            r = other.post('/api/director/control/arm', json={}, headers={'Origin':ORIGIN})
            self.assertEqual(r.status_code, 403)
            tab.cookies.set(COOKIE_NAME, first)
            self.assertEqual(tab.post('/api/director/control/arm',json={},headers={'Origin':ORIGIN}).status_code, 200)
            self.assertEqual(self.post('/api/director/lock').status_code, 200)
            self.assertEqual(tab.post('/api/director/control/arm',json={},headers={'Origin':ORIGIN}).status_code, 403)
            self.assertEqual(self.post('/auth/logout').status_code, 200)
            self.assertEqual(tab.get('/api/auth/session').status_code, 401)
            self.assertEqual(other.get('/api/auth/session').status_code, 200)

    def test_64_sessions_and_overflow_preserve_first_operator(self):
        self.login()
        first = self.client.cookies.get(COOKIE_NAME)
        for _ in range(63): self.login(unlock=False)
        r = self.client.post('/auth/session',json={'token':CONTROL},headers={'Origin':ORIGIN})
        self.assertEqual(r.status_code,429)
        self.assertEqual(r.json()['error']['code'],'too_many_sessions')
        self.assertIsNotNone(self.policy.registry.get_session(first,touch=False))
        self.assertEqual(self.policy.registry.get_session(first,touch=False).director_cookie,DIRECTOR_COOKIE)

    def test_background_queries_do_not_extend_idle_deadline(self):
        now = [100000.0]
        self.policy.registry = SessionRegistry(clock=lambda:now[0])
        self.login()
        sid = self.client.cookies.get(COOKIE_NAME)
        initial = self.policy.registry.get_session(sid,touch=False).last_seen_at
        for path in ('/api/auth/session','/api/director/overview?panels=status,sources',
                     '/api/director/preview/tv1.bmp','/api/director/capabilities','/api/director/hotkeys','/api/logs'):
            now[0] += 60
            self.assertEqual(self.get(path).status_code,200,path)
            self.assertEqual(self.policy.registry.get_session(sid,touch=False).last_seen_at,initial)
        now[0] = initial+4*3600
        self.assertEqual(self.get('/api/auth/session').status_code,401)

    def test_bearer_never_inherits_browser_operator(self):
        self.login()
        auth = {'Authorization':'Bearer '+CONTROL}
        self.assertEqual(self.client.post('/api/voice',json={},headers=auth).status_code,200)
        count = len(self.upstream.calls)
        for method,path,body in (
            ('GET','/api/director/overview',None),('GET','/api/director/capabilities',None),
            ('GET','/api/director/preview/tv1.bmp',None),('GET','/api/director/hotkeys',None),
            ('POST','/api/director/hotkeys/resume',{}),
            ('POST','/api/director/unlock',{'operator_token':OPERATOR}),
            ('POST','/api/director/control/disarm',{}),('POST','/api/director/lock',{}),
        ):
            r = self.client.request(method,path,json=body,headers=auth)
            self.assertEqual(r.status_code,403,path)
        self.assertEqual(len(self.upstream.calls),count)

    def test_login_fields_failed_operator_and_security_headers(self):
        r = self.client.post('/auth/session',json={'token':CONTROL,'operator_token':'wrong'},headers={'Origin':ORIGIN})
        self.assertEqual(r.status_code,200)
        self.assertEqual(set(r.json()),{'schema_version','status','authenticated','mode','expires_at',
                                       'operator_state','director_unlocked','director_error','checked_at'})
        self.assertFalse(r.json()['director_unlocked'])
        self.assertIsNotNone(r.json()['director_error'])
        self.assertTrue(r.json()['authenticated'])
        for value in (r,self.client.get('/auth'),self.get('/api/auth/session')):
            self.assertEqual(value.headers['cache-control'],'no-store')
            self.assertEqual(value.headers['x-frame-options'],'DENY')
            self.assertIn("frame-ancestors 'none'",value.headers['content-security-policy'])
        for secret in (CONTROL,OPERATOR,DIRECTOR_COOKIE,self.client.cookies.get(COOKIE_NAME)):
            self.assertNotIn(secret,r.text)

    def test_cookie_csrf_duplicate_cookie_host_and_panel_validation(self):
        self.login()
        for headers in ({},{'Origin':'http://127.0.0.1:35890'},{'Origin':'https://evil.invalid'}):
            self.assertEqual(self.client.post('/api/director/control/disarm',json={},headers=headers).status_code,403)
        self.assertEqual(self.client.get('/api/director/overview').status_code,403)
        self.assertEqual(self.client.get('/api/director/overview',headers={'Sec-Fetch-Site':'same-site'}).status_code,403)
        self.assertEqual(self.get('/api/director/overview?panels=invalid').status_code,400)
        self.assertEqual(self.get('/api/director/overview?panels=status&panels=layout').status_code,400)
        self.assertEqual(self.client.get('/api/auth/session',headers={'Host':'evil.invalid'}).status_code,403)
        cookie=self.client.cookies.get(COOKIE_NAME)
        r=self.client.get('/api/auth/session',headers={'Cookie':f'{COOKIE_NAME}={cookie}; {COOKIE_NAME}={cookie}'})
        self.assertEqual(r.status_code,401)
        self.assertFalse(r.json()['authenticated'])

    def test_real_upstream_headers_are_constructed_not_forwarded(self):
        self.login()
        r=self.client.post('/api/director/control/arm',json={},headers={
            'Origin':ORIGIN,'Cookie':f'{COOKIE_NAME}={self.client.cookies.get(COOKIE_NAME)}; unrelated=private',
            'X-Forwarded-Host':'evil.invalid'})
        self.assertEqual(r.status_code,200)
        _,path,headers,_=self.upstream.calls[-1]
        self.assertEqual(path,'/api/control/arm')
        self.assertEqual(headers['Host'],self.upstream.url.removeprefix('http://'))
        self.assertEqual(headers['Origin'],self.upstream.url)
        self.assertEqual(headers['Cookie'],'hongwai_director_session='+DIRECTOR_COOKIE)
        self.assertNotIn('Authorization',headers)
        self.assertNotIn('X-Forwarded-Host',headers)

    def test_preview_wire_gzip_decoding_and_set_cookie_stripping(self):
        self.login()
        for encoding in ('identity','gzip','gzip;q=0'):
            r=self.client.get('/api/director/preview/tv1.bmp',headers={
                'Sec-Fetch-Site':'same-origin','Accept-Encoding':encoding})
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.content,bmp())  # httpx decodes wire gzip automatically.
            self.assertEqual(r.headers.get('content-encoding'),'gzip' if encoding=='gzip' else None)
            self.assertEqual(r.headers['vary'],'Accept-Encoding')
            self.assertEqual(r.headers['cache-control'],'no-store')
            self.assertNotIn('set-cookie',r.headers)
            self.assertEqual(self.upstream.calls[-1][2]['Accept-Encoding'],'gzip')

    def test_partial_and_all_failed_overview_and_epoch_change(self):
        self.login()
        def partial(method,path,body):
            if path=='/api/control/status': return 200,{}, {'boot_epoch':'one'}
            return 503,{}, {'error':'source_offline'}
        self.upstream.reply=partial
        r=self.get('/api/director/overview?panels=status,sources')
        self.assertEqual(r.status_code,200)
        self.assertTrue(r.json()['partial'])
        self.assertEqual(r.json()['panels']['sources']['error']['code'],'source_offline')
        self.assertFalse(r.json()['panels']['status']['stale'])
        r=self.get('/api/director/overview?panels=sources')
        self.assertEqual(r.status_code,502)
        self.assertIn('panels',r.json())
        count=[0]
        def restart(method,path,body):
            if path=='/api/control/status':
                count[0]+=1
                return 200,{}, {'boot_epoch':str(count[0])}
            return 200,{}, {'ok':True}
        self.upstream.reply=restart
        r=self.get('/api/director/overview?panels=status,sources')
        self.assertEqual(r.status_code,502)
        self.assertIsNone(r.json()['boot_epoch'])
        for panel in r.json()['panels'].values():
            self.assertIsNone(panel['data'])
            self.assertEqual(panel['error']['code'],'director_restarted')

    def test_configuration_and_action_routes_and_all_receipt_states(self):
        self.login()
        r=self.post('/api/director/control/disarm')
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()['result_kind'],'configuration')
        self.assertIn('data',r.json()); self.assertNotIn('receipt',r.json())
        r=self.post('/api/director/program/select',{'source_id':'camera-1'})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()['result_kind'],'action')
        self.assertEqual(r.json()['receipt']['request_id'],self.upstream.calls[-1][3]['request_id'])
        for state in ('submitted','completed','failed','unknown'):
            self.upstream.reply=lambda m,p,b: (200,{},dict(action_id='a',request_id=b['request_id'],status=state,reason='not_armed'))
            r=self.post('/api/director/presentation/next')
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json()['receipt']['status'],state)
            self.assertEqual(r.json()['receipt']['error']['code'],'not_armed')

    def test_unknown_error_and_redirect_never_leak_credentials(self):
        self.login()
        secret=' '.join((CONTROL,OPERATOR,DIRECTOR_COOKIE))
        self.upstream.reply=lambda m,p,b:(500,{'Set-Cookie':secret},{'error':secret,'traceback':secret})
        capture=io.StringIO(); handler=logging.StreamHandler(capture)
        logging.getLogger().addHandler(handler)
        try: r=self.post('/api/director/control/arm')
        finally: logging.getLogger().removeHandler(handler)
        self.assertEqual(r.status_code,500)
        for value in (CONTROL,OPERATOR,DIRECTOR_COOKIE):
            self.assertNotIn(value,r.text); self.assertNotIn(value,capture.getvalue())
        self.assertEqual(r.json()['error']['code'],'director_error')
        calls=len(self.upstream.calls)
        self.upstream.reply=lambda m,p,b:(302,{'Location':'http://evil.invalid/'},b'')
        self.assertEqual(self.post('/api/director/control/arm').status_code,502)
        self.assertEqual(len(self.upstream.calls),calls+1)

    def test_rate_limit_failed_login_and_unlock(self):
        for _ in range(20):
            r=self.client.post('/auth/session',json={'token':'wrong'},headers={'Origin':ORIGIN})
            self.assertEqual(r.status_code,401)
        self.assertEqual(self.client.post('/auth/session',json={'token':CONTROL},headers={'Origin':ORIGIN}).status_code,429)
        self.policy._failures.clear()
        self.login(unlock=False)
        for _ in range(20): self.assertEqual(self.post('/api/director/unlock',{'operator_token':'wrong'}).status_code,401)
        self.assertEqual(self.post('/api/director/unlock',{'operator_token':OPERATOR}).status_code,429)

    def test_json_limits_and_forbidden_proxy_routes(self):
        self.login()
        for path in ('recognition_session/rotate','proposals','bridge','anything'):
            self.assertEqual(self.post('/api/director/'+path).status_code,404)
        for raw in ('{"target":"program","target":"ir"}', '{"target":NaN}', '[]'):
            r=self.client.post('/api/director/control/lock',content=raw,headers={'Origin':ORIGIN,'Content-Type':'application/json'})
            self.assertEqual(r.status_code,400)
        r=self.client.post('/api/director/credentials',content=b'x'*65537,headers={'Origin':ORIGIN,'Content-Type':'application/json'})
        self.assertEqual(r.status_code,413)


class ProxyConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.policy=AccessPolicy([ORIGIN]); self.policy.initialize(CONTROL)
        self.proxy=DirectorOperatorProxy('http://127.0.0.1:35890',self.policy,queue_timeout_s=1)
        self.addCleanup(self.proxy.close)
        self.s=self.policy.registry.create_session()
        self.policy.registry.set_director_cookie_if_version(self.s.session_id,1,DIRECTOR_COOKIE,utc_now())
        self.sid=self.s.session_id

    async def wait_event(self,event):
        self.assertTrue(await asyncio.to_thread(event.wait,1),'worker did not reach barrier')

    async def test_late_unlock_after_lock_or_logout_cannot_resurrect(self):
        for revoke in ('lock','logout'):
            with self.subTest(revoke=revoke):
                s=self.policy.registry.create_session()
                entered,release=threading.Event(),threading.Event()
                def http(*a,**kw):
                    entered.set(); release.wait(2)
                    return 204,[('Set-Cookie','hongwai_director_session='+DIRECTOR_COOKIE)],b''
                with patch.object(self.proxy,'_http',side_effect=http):
                    task=asyncio.create_task(self.proxy.unlock(s.session_id,OPERATOR))
                    try:
                        await self.wait_event(entered)
                        if revoke=='lock': self.policy.registry.lock_director(s.session_id)
                        else: self.policy.registry.delete_session(s.session_id)
                    finally: release.set()
                    with self.assertRaises(ProxyError): await task
                current=self.policy.registry.get_session(s.session_id,touch=False)
                self.assertTrue(current is None or current.director_cookie is None)

    async def test_queued_write_rechecks_lock_or_logout_before_network(self):
        for revoke in ('lock','logout'):
            s=self.policy.registry.create_session()
            self.policy.registry.set_director_cookie_if_version(s.session_id,1,DIRECTOR_COOKIE,utc_now())
            for _ in range(4): self.proxy.control_sem.acquire()
            with patch.object(self.proxy,'_http') as http:
                task=asyncio.create_task(self.proxy.write(s.session_id,'POST','control/arm',{}))
                await asyncio.sleep(.03)
                if revoke=='lock': self.policy.registry.lock_director(s.session_id)
                else: self.policy.registry.delete_session(s.session_id)
                for _ in range(4): self.proxy.control_sem.release()
                with self.assertRaises(ProxyError): await task
                http.assert_not_called()

    async def test_401_revokes_and_timeout_retains_cookie_no_write_retry(self):
        with patch.object(self.proxy,'_http',return_value=(401,[],b'{}')):
            with self.assertRaises(ProxyError): await self.proxy.write(self.sid,'POST','control/arm',{})
        s=self.policy.registry.get_session(self.sid,touch=False)
        self.assertEqual(s.director_state,'expired'); self.assertIsNone(s.director_cookie)
        self.policy.registry.set_director_cookie_if_version(self.sid,s.auth_version,DIRECTOR_COOKIE,utc_now())
        with patch.object(self.proxy,'_http',side_effect=ProxyError('connection_timeout',504)) as http:
            with self.assertRaises(ProxyError) as caught: await self.proxy.write(self.sid,'POST','presentation/next',{})
            self.assertEqual(caught.exception.error['code'],'director_outcome_unknown')
            self.assertFalse(caught.exception.error['retryable'])
            self.assertEqual(http.call_count,1)
        s=self.policy.registry.get_session(self.sid,touch=False)
        self.assertEqual(s.director_state,'unavailable'); self.assertEqual(s.director_cookie,DIRECTOR_COOKIE)
        with patch.object(self.proxy,'_http',return_value=(200,[],b'{"ok":true}')):
            await self.proxy.write(self.sid,'POST','control/disarm',{})
        self.assertEqual(self.policy.registry.get_session(self.sid,touch=False).director_state,'unlocked')

    async def test_disarm_not_blocked_by_full_preview_and_control_pools(self):
        entered,release=threading.Event(),threading.Event(); counts=[0]; lock=threading.Lock()
        def http(method,path,**kw):
            if path.startswith('/api/preview/'):
                with lock:
                    counts[0]+=1
                    if counts[0]==2: entered.set()
                release.wait(2)
                return 200,[('Content-Type','image/bmp')],bmp()
            return 200,[],b'{"armed":false}'
        with patch.object(self.proxy,'_http',side_effect=http):
            tasks=[asyncio.create_task(self.proxy.preview(self.sid,tv)) for tv in ('tv1','tv2')]
            try:
                await self.wait_event(entered)
                for _ in range(4): self.proxy.control_sem.acquire()
                try:
                    result=await asyncio.wait_for(self.proxy.write(self.sid,'POST','control/disarm',{}),.5)
                    self.assertFalse(result['data']['armed'])
                    self.assertFalse(release.is_set())
                finally:
                    for _ in range(4): self.proxy.control_sem.release()
            finally:
                release.set()
                await asyncio.gather(*tasks)

    async def test_same_session_panel_sets_coalesce_but_other_sessions_do_not(self):
        entered,release=threading.Event(),threading.Event(); counts=Counter(); lock=threading.Lock()
        def http(method,path,**kw):
            with lock: counts[path]+=1
            if path=='/api/sources': entered.set(); release.wait(2)
            return 200,[],b'{"boot_epoch":"one"}'
        with patch.object(self.proxy,'_http',side_effect=http):
            a=asyncio.create_task(self.proxy.overview(self.sid,['sources','status']))
            await self.wait_event(entered)
            b=asyncio.create_task(self.proxy.overview(self.sid,['status','sources']))
            await asyncio.sleep(.03)
            release.set()
            ra,rb=await asyncio.gather(a,b)
            self.assertEqual(ra,rb); self.assertEqual(counts['/api/sources'],1)
            other=self.policy.registry.create_session()
            self.policy.registry.set_director_cookie_if_version(other.session_id,1,DIRECTOR_COOKIE,utc_now())
            await self.proxy.overview(other.session_id,['sources'])
            self.assertEqual(counts['/api/sources'],2)

    async def test_queue_timeout_and_cancelled_worker_keep_bounded_permits(self):
        entered,release=threading.Event(),threading.Event()
        def work(): entered.set(); release.wait(2)
        task=asyncio.create_task(self.proxy._run('preview',work))
        try:
            await self.wait_event(entered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            self.assertTrue(self.proxy.preview_sem.acquire(False))
            self.assertFalse(self.proxy.preview_sem.acquire(False))
            self.proxy.queue_timeout_s=.03
            with self.assertRaises(ProxyError) as caught: await self.proxy._run('preview',lambda:None)
            self.assertEqual(caught.exception.error['code'],'director_busy')
            self.proxy.preview_sem.release()
        finally: release.set()


class ValidationTests(unittest.TestCase):
    def test_preview_double_limits_bmp_header_and_gzip_exact_wire(self):
        headers=[('Content-Type','image/bmp'),('Content-Encoding','gzip'),('Set-Cookie','secret')]
        compressed=gzip.compress(bmp())
        wire,out=DirectorOperatorProxy._bmp(headers,compressed,True)
        self.assertEqual(wire,compressed); self.assertEqual(out['Content-Encoding'],'gzip')
        plain,out=DirectorOperatorProxy._bmp(headers,compressed,False)
        self.assertEqual(plain,bmp()); self.assertNotIn('Content-Encoding',out)
        limit=DirectorOperatorProxy.MAX_PREVIEW
        for body in (b'x'*(limit+1),gzip.compress(b'x'*(limit+1))):
            with self.assertRaises(ProxyError) as caught: DirectorOperatorProxy._bmp(headers,body,False)
            self.assertEqual(caught.exception.error['code'],'director_response_too_large')
        for body in (gzip.compress(b'not bmp'),compressed[:-5],compressed+compressed):
            with self.assertRaises(ProxyError): DirectorOperatorProxy._bmp(headers,body,False)
        wrong=bytearray(bmp()); struct.pack_into('<i',wrong,18,999999)
        with self.assertRaises(ProxyError): DirectorOperatorProxy._bmp([('Content-Type','image/bmp')],bytes(wrong),False)
        with self.assertRaises(ProxyError): DirectorOperatorProxy._bmp([('Content-Type','text/html')],bmp(),False)
        self.assertFalse(_accepts_gzip('gzip;q=0')); self.assertTrue(_accepts_gzip('br, gzip;q=0.5'))

    def test_all_frozen_write_routes_and_invalid_fields(self):
        region=dict(region_id='one',source_id='s1',rect=dict(x=0,y=0,w=1,h=1),z_order=0,fit='contain')
        cases=[('POST',p,{}) for p in ('control/arm','control/disarm','layout/apply','layout/discard','tv3/window/restore')]
        cases += [('POST',p,{'target':'program'}) for p in ('control/lock','control/resume','control/override')]
        cases += [
            ('POST','sources',dict(source_id='s1',alias='来源',endpoint=dict(host='192.168.1.2',port=21118,remote_display=0))),
            ('POST','sources/s1/connect',{}),('POST','sources/s1/disconnect',{}),('DELETE','sources/s1',{}),
            ('POST','credentials',dict(credential_ref='密码组',secret='password')),
            ('DELETE','credentials/密码组',{}),('PUT','layout/draft',dict(name='布局',regions=[region])),
            ('POST','program/select',{'source_id':'s1'}),
            ('POST','outputs/bind',dict(role='tv1_layout',device_path='device',alias='电视一')),
            ('DELETE','outputs/bind/tv1_layout',{}),('POST','presentation/target',{'backend':'html'}),
            ('POST','presentation/bind_deck',{'deck_id':'deck'}),('POST','presentation/prev',{}),
            ('POST','presentation/next',{}),('POST','presentation/goto',{'page':1,'click':0}),
            ('POST','presentation/place',{'dpi':96}),
            ('POST','tv3/window/place',dict(hwnd='0x123',pid=1,thread_id=2,class_name='Demo',mode='fit')),
        ]
        for method,path,body in cases:
            with self.subTest(path=path):
                upstream,value,kind=validate_write(method,path,body)
                self.assertTrue(upstream.startswith('/api/'))
                if kind=='action' and path!='presentation/place': self.assertTrue(value['request_id'])
                with self.assertRaises(ProxyError): validate_write(method,path,dict(body,unexpected=True))
        for path,body in (
            ('program/select',{'source_id':'../secret'}),('presentation/goto',{'page':True}),
            ('presentation/target',{'backend':'auto'}),('control/lock',{'target':'supervisor'}),
            ('outputs/bind',{'role':[],'device_path':'x','alias':'x'}),
            ('sources/s1/connect',{'url':'http://evil.invalid'}),
        ):
            with self.subTest(path=path), self.assertRaises(ProxyError): validate_write('POST',path,body)
        for path in ('control/recognition_session/rotate','proposals','../auth/session','sources/s1/connect/extra'):
            with self.assertRaises(ProxyError): validate_write('POST',path,{})

    def test_expiry_capacity_rotation_and_registry_snapshots(self):
        now=[0.0]; registry=SessionRegistry(clock=lambda:now[0],max_sessions=1)
        s=registry.create_session(); s.director_cookie='cannot mutate registry'
        self.assertIsNone(registry.get_session(s.session_id,touch=False).director_cookie)
        self.assertIsNone(registry.create_session())
        now[0]=4*3600
        self.assertIsNotNone(registry.create_session())
        registry.clear_all(); now[0]=0
        s=registry.create_session()
        for hour in (3,6,9): now[0]=hour*3600; self.assertIsNotNone(registry.get_session(s.session_id))
        now[0]=12*3600
        self.assertIsNone(registry.get_session(s.session_id))
        policy=AccessPolicy([ORIGIN]); policy.initialize(CONTROL)
        s=policy.registry.create_session(); policy.initialize('new-'+'x'*40)
        self.assertIsNone(policy.registry.get_session(s.session_id))

    def test_fixed_loopback_only_and_unknown_error_redaction(self):
        for url in ('http://evil.invalid:80','http://127.0.0.1:80/path','https://127.0.0.1:80',
                    'http://127.0.0.1:80@evil.invalid','http://127.0.0.1:0'):
            with self.assertRaises(ValueError): DirectorOperatorProxy(url,AccessPolicy([ORIGIN]))
        for code in (OPERATOR,{'token':CONTROL},None):
            result=translate_director_error(code)
            self.assertEqual(result['code'],'director_error')
            self.assertNotIn(CONTROL,str(result)); self.assertNotIn(OPERATOR,str(result))


if __name__ == '__main__': unittest.main()
