"""ASGI access boundary shared by main and manual servers, including WebSockets."""
import secrets
from typing import Optional
from http.cookies import SimpleCookie
from starlette.responses import JSONResponse, HTMLResponse, RedirectResponse
from starlette.requests import Request

LOGIN_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>开发控制台登录</title><body><h1>开发控制台</h1>
<p>输入本次开发启动窗口显示的控制令牌。令牌仅用于本次运行。</p>
<form id="login"><label>控制令牌 <input id="token" type="password" autocomplete="off" required></label>
<button>登录</button></form><p id="status" role="status"></p>
<script>document.querySelector('#login').addEventListener('submit',async e=>{
e.preventDefault();const r=await fetch('/auth/session',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({token:document.querySelector('#token').value})});
document.querySelector('#token').value='';if(r.ok)location.assign('/');
else document.querySelector('#status').textContent='登录失败，请检查本次控制令牌';});</script>
</body></html>"""


class AccessPolicy:
    def __init__(self, allowed_origins, cookie_name='hongwai_next_session'):
        self.allowed_origins = frozenset(allowed_origins)
        self.cookie_name = cookie_name
        self.token = None
        self.session = None
        self.bridge_token = None
        self.allow_bridge_first_message_auth = True

    def set_bridge_token(self, token: Optional[str]):
        if token is not None and (not isinstance(token, str) or len(token) < 32):
            raise ValueError('Bridge token must contain at least 32 characters')
        self.bridge_token = token

    def verify_bridge_token(self, token: Optional[str]) -> bool:
        return isinstance(token, str) and self._equal(token, self.bridge_token or self.token)

    def initialize(self, token):
        if not token or len(token) < 32:
            raise ValueError('HONGWAI_CONTROL_TOKEN must contain at least 32 characters; use scripts/start_dev.py')
        self.token = token
        self.session = secrets.token_urlsafe(32)

    def _equal(self, actual, expected):
        return bool(actual and expected and secrets.compare_digest(actual.encode(), expected.encode()))

    def authorized(self, headers):
        if self._equal(headers.get('authorization', ''), 'Bearer ' + self.token if self.token else None):
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get('cookie', ''))
            value = cookie.get(self.cookie_name)
            return self._equal(value.value if value else None, self.session)
        except Exception:
            return False


class ControlAccessMiddleware:
    def __init__(self, app, policy):
        self.app = app
        self.policy = policy

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        headers = {k.decode('latin1').lower():v.decode('latin1') for k,v in scope['headers']}
        origin = headers.get('origin')
        origin_ok = origin is None or origin in self.policy.allowed_origins
        path = scope.get('path', '/')
        is_ws = scope['type'] == 'websocket'
        if is_ws and path == '/ws/ppt_bridge':
            preauth = origin_ok and self.policy.authorized(headers)
            if preauth or self.policy.allow_bridge_first_message_auth:
                scope['hongwai_bridge_preauthenticated'] = preauth
                scope['hongwai_access_policy'] = self.policy
                return await self.app(scope, receive, send)
            return await send({'type': 'websocket.close', 'code': 1008})
        if not origin_ok:
            if is_ws:
                return await send({'type':'websocket.close','code':1008})
            return await JSONResponse({'detail':'Origin not allowed'},status_code=403)(scope,receive,send)
        if (not is_ws and scope['method'] == 'OPTIONS' and origin is not None
                and 'access-control-request-method' in headers):
            return await self.app(scope, receive, send)  # CORS preflight has no action
        if not is_ws and path == '/auth' and scope['method'] == 'GET':
            return await HTMLResponse(LOGIN_HTML, headers={'Cache-Control':'no-store'})(scope,receive,send)
        if not is_ws and path == '/auth/session' and scope['method'] == 'POST':
            # Bound login body size without allowing unbounded request buffering.
            payload = bytearray()
            while True:
                event = await receive()
                if event['type'] == 'http.disconnect':
                    return
                payload.extend(event.get('body',b''))
                if len(payload) > 2048:
                    return await JSONResponse({'detail':'Payload too large'},status_code=413)(scope,receive,send)
                if not event.get('more_body'):
                    break
            import json
            try:
                token = json.loads(payload).get('token')
            except (ValueError, AttributeError):
                token = None
            if not isinstance(token,str) or not self.policy._equal(token,self.policy.token):
                return await JSONResponse({'detail':'Unauthorized'},status_code=401)(scope,receive,send)
            response = JSONResponse({'status':'success'},headers={'Cache-Control':'no-store'})
            response.set_cookie(self.policy.cookie_name,self.policy.session,httponly=True,
                                samesite='strict',secure=scope.get('scheme')=='https')
            return await response(scope,receive,send)
        # Static code/assets contain no runtime data. All pages, API, docs and WS require auth.
        if not is_ws and path.startswith('/static/'):
            return await self.app(scope,receive,send)
        if not self.policy.authorized(headers):
            if is_ws:
                return await send({'type':'websocket.close','code':1008})
            if scope['method']=='GET' and not path.startswith(('/api/','/ws/','/docs','/openapi')):
                return await RedirectResponse('/auth',status_code=303)(scope,receive,send)
            return await JSONResponse({'detail':'Unauthorized'},status_code=401)(scope,receive,send)
        return await self.app(scope,receive,send)
