"""Shared browser-session boundary for both HTTP entry points and WebSockets."""
import asyncio
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.cookies import SimpleCookie
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

from starlette.responses import JSONResponse, HTMLResponse, RedirectResponse


def utc_now():
    return datetime.now(timezone.utc).isoformat()


SECURITY_HEADERS = {'Cache-Control': 'no-store', 'X-Frame-Options': 'DENY',
                    'Content-Security-Policy': "frame-ancestors 'none'"}

LOGIN_HTML = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>登录工作台</title>
<style>body{font:16px system-ui;background:#edf2f7;color:#183047;margin:0;display:grid;min-height:100vh;place-items:center}main{background:white;padding:36px;border-radius:20px;box-shadow:0 12px 45px #18304720;width:min(360px,80vw)}input,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0;border-radius:8px;border:1px solid #becbd7}button{background:#175ecc;color:white;cursor:pointer}p{line-height:1.6}summary{cursor:pointer}</style>
<main><h1>欢迎使用工作台</h1><p>桌面程序会自动登录。浏览器访问时，请粘贴启动窗口中的整行口令，或分别填写。</p>
<form id="login"><label for="token">启动口令或声控口令</label><input id="token" type="password" autocomplete="off" required>
<details><summary>分别填写导播口令</summary><input id="operator" type="password" autocomplete="off" aria-label="导播口令" placeholder="导播口令（选填）"></details><button>进入工作台</button></form><p id="status" role="status"></p></main>
<script>document.querySelector('#login').addEventListener('submit',async e=>{e.preventDefault();const i=document.querySelector('#token'),o=document.querySelector('#operator');let raw=i.value,body={token:raw};i.value='';if(o.value)body.operator_token=o.value;o.value='';try{const p=raw.indexOf('{');if(p>=0){const v=JSON.parse(raw.slice(p));body={token:v.control_token};if(typeof v.operator_token==='string')body.operator_token=v.operator_token;}raw='';const r=await fetch('/auth/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});body={};if(r.ok)location.assign('/');else document.querySelector('#status').textContent='登录失败，请检查口令或稍后重试';}catch{document.querySelector('#status').textContent='暂时无法登录，请检查口令和服务连接';}});</script></html>'''


@dataclass
class BrowserSession:
    session_id: str
    created_at: float
    last_seen_at: float
    expires_at: float
    auth_version: int = 1
    director_cookie: str = None
    director_state: str = 'locked'
    director_checked_at: str = None


class SessionRegistry:
    def __init__(self, *, clock=time.time, max_sessions=64):
        self.clock, self.max_sessions = clock, max_sessions
        self._lock = threading.RLock()
        self._sessions = {}

    def _get(self, sid):
        s = self._sessions.get(sid)
        now = self.clock()
        if s and (now >= s.expires_at or now - s.last_seen_at >= 4*3600):
            del self._sessions[sid]
            return None
        return s

    def create_session(self):
        with self._lock:
            for sid in list(self._sessions):
                self._get(sid)
            if len(self._sessions) >= self.max_sessions:
                return None
            now = self.clock()
            s = BrowserSession(secrets.token_urlsafe(32), now, now, now+12*3600)
            self._sessions[s.session_id] = s
            return replace(s)

    def get_session(self, cookie_val, *, touch=True):
        with self._lock:
            s = self._get(cookie_val)
            if s and touch:
                s.last_seen_at = self.clock()
            return replace(s) if s else None

    def delete_session(self, session_id):
        with self._lock:
            self._sessions.pop(session_id, None)

    def lock_director(self, session_id):
        with self._lock:
            s = self._get(session_id)
            if s:
                s.director_cookie = None
                s.director_state = 'locked'
                s.director_checked_at = utc_now()
                s.auth_version += 1
            return replace(s) if s else None

    def set_director_cookie_if_version(self, session_id, expected_version, cookie_val, checked_at):
        with self._lock:
            s = self._get(session_id)
            if not s or s.auth_version != expected_version:
                return False
            s.director_cookie, s.director_state = cookie_val, 'unlocked'
            s.director_checked_at = checked_at
            s.auth_version += 1
            return True

    def _mark(self, sid, version, state, checked):
        with self._lock:
            s = self._get(sid)
            if not s or s.auth_version != version:
                return False
            s.director_state, s.director_checked_at = state, checked
            if state == 'expired':
                s.director_cookie = None
                s.auth_version += 1
            return True

    def mark_director_expired(self, session_id, expected_version, checked_at):
        return self._mark(session_id, expected_version, 'expired', checked_at)

    def mark_director_unavailable(self, session_id, expected_version, checked_at):
        return self._mark(session_id, expected_version, 'unavailable', checked_at)

    def mark_director_available(self, session_id, expected_version, checked_at):
        return self._mark(session_id, expected_version, 'unlocked', checked_at)

    def clear_all(self):
        with self._lock:
            self._sessions.clear()


class AccessPolicy:
    def __init__(self, allowed_origins, cookie_name='hongwai_next_session', *, allowed_hosts=None):
        self.allowed_origins = frozenset(allowed_origins)
        self.allowed_hosts = frozenset(allowed_hosts if allowed_hosts is not None else
                                       [urlsplit(o).netloc.lower() for o in allowed_origins])
        self.cookie_name = cookie_name
        self.token = self.bridge_token = None
        self.registry = SessionRegistry()
        self.allow_bridge_first_message_auth = True
        self.mode, self.director_proxy = 'standalone', None
        self._failures, self._rate_lock = {}, threading.Lock()
        self._compat_session = None

    @property
    def session(self):
        return self._compat_session

    def initialize(self, token):
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError('HONGWAI_CONTROL_TOKEN must contain at least 32 characters; use scripts/start_dev.py')
        self.token = token
        self.registry.clear_all()
        self._compat_session = secrets.token_urlsafe(32)

    def set_bridge_token(self, token):
        if token is not None and (not isinstance(token, str) or len(token) < 32):
            raise ValueError('Bridge token must contain at least 32 characters')
        self.bridge_token = token

    def _equal(self, actual, expected):
        return bool(isinstance(actual, str) and isinstance(expected, str) and actual and expected
                    and secrets.compare_digest(actual.encode(), expected.encode()))

    def verify_bridge_token(self, token):
        return self._equal(token, self.bridge_token or self.token)

    def authenticate(self, headers, *, touch=False):
        if self._equal(headers.get('authorization'), 'Bearer '+self.token if self.token else None):
            return 'bearer', None
        raw = headers.get('cookie', '')
        if sum(p.strip().split('=', 1)[0] == self.cookie_name for p in raw.split(';')) != 1:
            return None, None
        try:
            cookie = SimpleCookie(); cookie.load(raw)
            value = cookie.get(self.cookie_name)
            s = self.registry.get_session(value.value, touch=touch) if value else None
            return ('cookie', s) if s else (None, None)
        except Exception:
            return None, None

    def authorized(self, headers):
        return self.authenticate(headers)[0] is not None

    def limited(self, key, *, failure=False):
        with self._rate_lock:
            now = time.monotonic()
            for k in list(self._failures):
                q = self._failures[k]
                while q and q[0] <= now-60: q.popleft()
                if not q: del self._failures[k]
            q = self._failures.setdefault(key, deque())
            if failure: q.append(now)
            return len(q) >= 20

    def session_payload(self, s):
        return dict(schema_version=1, authenticated=s is not None, mode=self.mode,
                    expires_at=datetime.fromtimestamp(s.expires_at, timezone.utc).isoformat() if s else None,
                    operator_state=s.director_state if s else 'locked',
                    director_unlocked=bool(s and s.director_state == 'unlocked'), checked_at=utc_now())


class ControlAccessMiddleware:
    def __init__(self, app, policy):
        self.app, self.policy = app, policy

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        p = self.policy
        headers = {}
        for k, v in scope['headers']:
            k, v = k.decode('latin1').lower(), v.decode('latin1')
            if k in headers:
                headers[k] += ('; ' if k == 'cookie' else ',') + v
            else: headers[k] = v
        ws = scope['type'] == 'websocket'
        path, method = scope.get('path', '/'), scope.get('method', 'GET')
        async def respond(value, status=200):
            if ws: return await send({'type':'websocket.close', 'code':1008})
            return await JSONResponse(value, status_code=status, headers=SECURITY_HEADERS)(scope, receive, send)
        async def fail(code, status):
            from app.control.director_operator_proxy import translate_director_error
            return await respond({'schema_version':1, 'error':translate_director_error(code)}, status)
        host = headers.get('host', '').lower()
        # testserver is only Starlette's in-process test transport, never a listener binding.
        if host != 'testserver' and host not in p.allowed_hosts:
            return await fail('invalid_host', 403)
        origin = headers.get('origin')
        origin_ok = origin in p.allowed_origins
        if ws and path == '/ws/ppt_bridge':
            preauth = origin_ok and p.authorized(headers)
            if preauth or p.allow_bridge_first_message_auth:
                scope['hongwai_bridge_preauthenticated'] = preauth
                scope['hongwai_access_policy'] = p
                return await self.app(scope, receive, send)
            return await fail('auth_failed', 403)
        if origin is not None and not origin_ok:
            return await fail('invalid_origin', 403)
        if not ws and method == 'OPTIONS' and origin_ok and 'access-control-request-method' in headers:
            return await self.app(scope, receive, send)
        if not ws and path == '/auth' and method == 'GET':
            return await HTMLResponse(LOGIN_HTML, headers=SECURITY_HEADERS)(scope, receive, send)
        rate_path = path in ('/auth/session', '/auth/logout', '/api/director/unlock') and method == 'POST'
        rate_key = ((scope.get('client') or ('local',))[0], path)
        if rate_path and p.limited(rate_key): return await fail('rate_limited', 429)
        if not ws and path == '/auth/session' and method == 'POST':
            if not origin_ok: return await fail('invalid_origin', 403)
            payload = bytearray()
            while True:
                event = await receive()
                if event['type'] == 'http.disconnect': return
                payload.extend(event.get('body', b''))
                if len(payload) > 2048: return await fail('invalid_request', 413)
                if not event.get('more_body'): break
            try:
                body = json.loads(payload)
                valid = isinstance(body, dict) and p._equal(body.get('token'), p.token)
            except (ValueError, UnicodeError, RecursionError): valid = False
            if not valid:
                p.limited(rate_key, failure=True)
                return await fail('auth_failed', 401)
            s = p.registry.create_session()
            if not s: return await fail('too_many_sessions', 429)
            director_error = None
            if body.get('operator_token') is not None and p.mode == 'stack' and p.director_proxy:
                from app.control.director_operator_proxy import ProxyError
                try: await p.director_proxy.unlock(s.session_id, body['operator_token'])
                except ProxyError as exc: director_error = exc.error
            s = p.registry.get_session(s.session_id, touch=False)
            if not s: return await fail('auth_failed', 401)
            result = p.session_payload(s)
            result.update(status='success', director_error=director_error)
            response = JSONResponse(result, headers=SECURITY_HEADERS)
            response.set_cookie(p.cookie_name, s.session_id, httponly=True, samesite='strict',
                                secure=scope.get('scheme') == 'https')
            return await response(scope, receive, send)
        kind, s = p.authenticate(headers)
        if not ws and path == '/api/auth/session' and method == 'GET':
            return await respond(p.session_payload(s), 200 if kind else 401)
        if not ws and path.startswith('/static/'):
            return await self.app(scope, receive, send)
        if not kind:
            if rate_path: p.limited(rate_key, failure=True)
            if not ws and method == 'GET' and not path.startswith(('/api/', '/ws/', '/docs', '/openapi')):
                return await RedirectResponse('/auth', status_code=303)(scope, receive, send)
            return await fail('auth_failed', 401)
        if kind == 'bearer' and (path.startswith('/api/director/') or path == '/auth/logout'):
            return await fail('operator_locked', 403)
        if kind == 'cookie':
            if (method in ('POST','PUT','DELETE','PATCH') or ws) and not origin_ok:
                return await fail('invalid_origin', 403)
            if method == 'GET' and path.startswith('/api/director/') and not origin_ok and headers.get('sec-fetch-site') != 'same-origin':
                return await fail('invalid_origin', 403)
            background = method == 'GET' and (path in ('/api/director/overview','/api/director/capabilities',
                                                        '/api/director/hotkeys','/api/logs')
                                              or path.startswith('/api/director/preview/'))
            if not background: p.registry.get_session(s.session_id, touch=True)
            scope['hongwai_session_id'] = s.session_id
        scope['hongwai_auth_kind'] = kind
        if not ws and path == '/auth/logout' and method == 'POST':
            p.registry.delete_session(s.session_id)
            response = JSONResponse({'schema_version':1,'status':'logged_out'}, headers=SECURITY_HEADERS)
            response.delete_cookie(p.cookie_name)
            return await response(scope, receive, send)
        async def secure_send(event):
            if event['type'] == 'http.response.start' and path.startswith('/api/'):
                event = dict(event)
                event['headers'] = [(k,v) for k,v in event.get('headers',[]) if k.lower() not in (b'cache-control',b'x-frame-options')]
                event['headers'] += [(b'cache-control',b'no-store'),(b'x-frame-options',b'DENY')]
            if rate_path and event['type'] == 'http.response.start' and event['status'] >= 400:
                p.limited(rate_key, failure=True)
            await send(event)
        return await self.app(scope, receive, secure_send)
