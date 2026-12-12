"""Session-scoped operator adapter. Never shares credentials with recognition.

HTTPConnection deliberately avoids environment proxies, redirects and automatic
content decoding. Every submitted worker owns its bounded permit until completion,
even when the calling ASGI task is cancelled.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from ipaddress import IPv4Address, IPv4Network
import json
import math
import re
import socket
import struct
import threading
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4
import zlib

from app.control_access import utc_now


_MESSAGES = {
    'invalid_hotkey_address': '请选择本机私网 IPv4 地址和 1024 至 65535 之间的端口',
    'hotkey_bind_failed': '无法启用热键监听，请检查网卡和端口占用',
    'hotkey_storage_error': '热键配置无法读取或保存，请检查 Windows 用户和数据目录',
    'invalid_hotkey_device': '请检查设备名称、关联来源和可选的发送端 IP',
    'invalid_hotkey_binding': '请检查重复组合键、保留键和动作目标',
    'invalid_hotkey_payload': '热键配置格式不正确，请刷新后重试',
    'too_many_hotkey_devices': '最多配对 32 台设备，请先吊销不再使用的设备',
    'config_changed': '其他窗口已修改配置，请重新载入后编辑',
    'device_revoked': '该热键设备已被吊销，请刷新设备列表',
    'step_unsupported': '演示页未提供可确认的动画步进',
    'manual_pending': '正在等待手动操作完成',
    'stale_view': '其他设备已手动切换画面',
    'invalid_cast_passphrase': '投屏口令格式不正确（须为 10~64 位常见可见字符，不含空格或 ? & # %）',
    'reserved_credential_ref': '该密码组名称为系统保留名称，请换一个名称',
    'overlay_not_found': '该画面尚未保存标签图片',
    'missing_overlay_bitmap': '请先生成或上传画面标签',
    'invalid_overlay': '画面标签参数不正确',
    'overlay_too_large': '画面标签尺寸过大',
    'invalid_base64': '画面标签图片数据不正确',
    'auth_failed': '登录口令不正确，请重新登录',
    'peer_disconnected': '来源电脑已断开连接',
    'source_not_in_tv1_layout': '请先将这路画面加入电视一布局',
    'source_offline': '这路画面尚未连接',
    'tv3_output_not_bound': '请先为演示绑定电视三',
    'tv3_output_pending_rebind': '电视三连接已变化，请重新核对绑定',
    'deck_mismatch': '当前演示文稿与绑定文稿不一致',
    'deck_unbound': '请先绑定演示文稿',
    'not_armed': '自动联动尚未开启', 'disarmed': '自动联动已暂停',
    'locked': '这项自动联动已锁定', 'target_locked': '这项自动联动已锁定',
    'manual_suppressed': '手动操作保护中，请稍后再试',
    'stale_fence': '控制状态已变化，请刷新后重试',
    'stale_capture_age': '识别结果已过期，请重新说一次',
    'connection_refused': '导播引擎尚未启动',
    'connection_timeout': '导播引擎响应超时',
    'remote_display_unavailable': '来源电脑的所选屏幕不可用',
    'source_not_found': '找不到这路画面', 'duplicate_source': '这路画面已存在',
    'invalid_or_duplicate_source': '画面来源无效或已存在',
    'credential_not_found': '找不到连接密码，请重新设置',
    'director_unreachable': '暂时无法连接导播引擎',
    'director_outcome_unknown': '结果待确认，请先刷新确认再决定是否重试',
    'operator_locked': '请先连接导播引擎', 'operator_expired': '导播登录已失效，请重新连接',
    'invalid_request': '提交的内容不正确，请检查后重试',
    'invalid_host': '访问地址不受信任', 'invalid_origin': '请从本机工作台操作',
    'rate_limited': '尝试次数过多，请稍后重试',
    'too_many_sessions': '当前登录会话过多，请先退出其他窗口后重试',
    'director_busy': '导播请求较多，请稍后重试',
    'director_invalid_response': '导播返回的数据异常，请刷新检查',
    'director_response_too_large': '导播返回的数据过大',
    'invalid_preview': '预览画面暂时不可用',
    'director_restarted': '导播引擎已重启，请刷新状态',
    'director_not_configured': '当前为独立声控模式，未配置导播引擎',
    'unknown_panel': '请求的面板不存在',
}


def translate_director_error(code, status_code=None):
    # Unknown upstream strings may contain secrets. Return only known codes.
    known = isinstance(code, str) and code in _MESSAGES
    safe = code if known else 'director_error'
    retry = safe in {'director_unreachable','connection_timeout','connection_refused',
                     'director_busy','rate_limited','too_many_sessions','director_restarted'}
    action = '稍后刷新检查' if retry else None
    if safe == 'too_many_sessions': action = '关闭多余浏览器标签或退出旧会话'
    if safe in ('operator_locked','operator_expired','auth_failed'): action = '重新连接登录态'
    if safe == 'director_outcome_unknown': action = '先刷新确认执行结果，勿重复点击'
    return dict(code=safe, message=_MESSAGES[code] if known else '操作未完成，请检查现场状态后重试',
                retryable=retry, suggested_action=action)


class ProxyError(Exception):
    def __init__(self, code, status=502):
        self.status_code = status
        self.error = translate_director_error(code, status)
        super().__init__(self.error['code'])


PANELS = {
    'cast': '/api/cast/status',
    'overlays': '/api/sources/overlays',
    'status':'/api/control/status', 'sources':'/api/sources', 'layout':'/api/layout',
    'physical':'/api/outputs/physical', 'bindings':'/api/outputs/bindings',
    'output_status':'/api/outputs/status', 'presentation':'/api/presentation/target',
    'credentials':'/api/credentials', 'tv3_windows':'/api/tv3/windows',
}
ROLES = {'tv1_layout','tv2_program','tv3_presentation','operator_console'}
IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


def _obj(v, required=(), optional=()):
    if not isinstance(v, dict) or set(v)-set(required)-set(optional) or set(required)-set(v):
        raise ProxyError('invalid_request', 400)


def _text(v, maximum=512, *, identifier=False):
    if not isinstance(v, str) or not v.strip() or len(v) > maximum or any(ord(c)<32 for c in v):
        raise ProxyError('invalid_request', 400)
    if identifier and not IDENTIFIER.fullmatch(v): raise ProxyError('invalid_request', 400)


def _integer(v, low, high):
    if type(v) is not int or not low <= v <= high: raise ProxyError('invalid_request', 400)


_HOTKEY_NETWORKS = tuple(IPv4Network(net) for net in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.1/32'))


def _hotkey_address(value):
    try:
        if isinstance(value, str) and any(IPv4Address(value) in net for net in _HOTKEY_NETWORKS):
            return
    except ValueError:
        pass
    raise ProxyError('invalid_hotkey_address', 400)


def _validate_hotkey_write(method, path, v):
    if (method, path) == ('PUT', 'hotkeys/listener'):
        _obj(v, ('enabled', 'bind_ip', 'port'))
        if type(v['enabled']) is not bool: raise ProxyError('invalid_request', 400)
        _hotkey_address(v['bind_ip'])
        _integer(v['port'], 1024, 65535)
        return
    if (method, path) == ('POST', 'hotkeys/resume'):
        _obj(v)
        return
    if (method, path) == ('POST', 'hotkeys/revoke'):
        _obj(v, ('device_id',))
    elif path == 'hotkeys/devices' and method in ('POST', 'PUT'):
        fields = ('name', 'source_id') + (('device_id', 'bindings', 'version') if method == 'PUT' else ())
        _obj(v, fields, ('allowed_ip',))
        _text(v['name'], 48)
        _text(v['source_id'], identifier=True)
        if v.get('allowed_ip') is not None: _hotkey_address(v['allowed_ip'])
        if method == 'POST': return
        _integer(v['version'], 1, 2**53-1)
        if not isinstance(v['bindings'], list) or len(v['bindings']) > 32:
            raise ProxyError('invalid_hotkey_binding', 400)
        ids, combos = set(), set()
        for binding in v['bindings']:
            _obj(binding, ('id', 'modifiers', 'vk', 'action'), ('source_id',))
            _text(binding['id'], 64, identifier=True)
            mods, vk = binding['modifiers'], binding['vk']
            _integer(mods, 0, 15)
            _integer(vk, 0x21, 0x87)
            if (binding['id'] in ids or (mods, vk) in combos or
                    not (0x21 <= vk <= 0x28 or 0x70 <= vk <= 0x87 and vk != 0x7b
                         or mods and (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5a or 0x60 <= vk <= 0x69))):
                raise ProxyError('invalid_hotkey_binding', 400)
            ids.add(binding['id'])
            combos.add((mods, vk))
            if binding['action'] == 'select_source':
                _text(binding.get('source_id'), identifier=True)
            elif binding['action'] not in ('step_prev', 'step_next', 'pause_auto', 'resume_auto') or 'source_id' in binding:
                raise ProxyError('invalid_hotkey_binding', 400)
    else:
        raise ProxyError('invalid_request', 404)
    if not isinstance(v['device_id'], str) or not re.fullmatch('[0-9a-f]{32}', v['device_id']):
        raise ProxyError('invalid_hotkey_device', 400)


def validate_write(method, path, payload):
    """Return a canonical upstream path, validated body and response category."""
    v = deepcopy(payload)
    kind = 'configuration'
    if path.startswith('hotkeys/'):
        _validate_hotkey_write(method, path, v)
    elif path in ('control/arm','control/disarm','layout/apply','layout/discard','tv3/window/restore') and method == 'POST':
        _obj(v)
    elif path in ('control/lock','control/resume','control/override') and method == 'POST':
        _obj(v, ('target',))
        if v['target'] not in ('program','layout','presentation','ir'): raise ProxyError('invalid_request',400)
    elif (path == 'sources' and method == 'POST') or (re.fullmatch(r'sources/[A-Za-z0-9_-]{1,128}', path) and method == 'PUT'):
        if method == 'POST':
            _obj(v, ('source_id','alias','endpoint'))
        else:
            _obj(v, ('alias','endpoint'), ('source_id',))
            if 'source_id' in v and v['source_id'] != path.split('/')[1]: raise ProxyError('invalid_request',400)
        if 'source_id' in v: _text(v['source_id'], identifier=True)
        _text(v['alias'])
        e = v['endpoint']; _obj(e, ('host','port','remote_display'), ('credential_ref',))
        _text(e['host'],253)
        if not re.fullmatch(r'[A-Za-z0-9_.:\-\[\]]+', e['host']): raise ProxyError('invalid_request',400)
        _integer(e['port'],1,65535); _integer(e['remote_display'],0,2**31-1)
        if e.get('credential_ref') is not None: _text(e['credential_ref'],128)
        if e.get('credential_ref') == '__cast_passphrase__': raise ProxyError('reserved_credential_ref',400)
    elif re.fullmatch(r'sources/[A-Za-z0-9_-]{1,128}/overlay', path):
        if method == 'DELETE': _obj(v)
        elif method == 'PUT':
            _obj(v, ('enabled','mode','text','style','x_permille','y_permille','width_permille','opacity','show_on_tv1','show_on_tv2'), ('width','height','bgra_b64'))
            for key in ('enabled','show_on_tv1','show_on_tv2'):
                if type(v[key]) is not bool: raise ProxyError('invalid_overlay',400)
            if v['mode'] not in ('text','image'): raise ProxyError('invalid_overlay',400)
            if not isinstance(v['text'],str) or len(v['text'])>40 or any(ord(c)<32 for c in v['text']): raise ProxyError('invalid_overlay',400)
            style=v['style']; _obj(style, ('preset','font_size'), ('font_family','text_color','orientation'))
            if style['preset'] not in ('dark','blue','red','orange','green','light','transparent') or style['font_size'] not in ('xs','sm','md','lg','xl'): raise ProxyError('invalid_overlay',400)
            for key,allowed in (('font_family',('yahei','heiti','songti','kaiti','fangsong')),('text_color',('auto','white','black','yellow','orange','blue','red','green')),('orientation',('horizontal','vertical'))):
                if key in style and style[key] not in allowed: raise ProxyError('invalid_overlay',400)
            for key,lo,hi in (('x_permille',0,1000),('y_permille',0,1000),('width_permille',50,1000),('opacity',51,255)): _integer(v[key],lo,hi)
            if v.get('bgra_b64') is None:
                if v.get('width') is not None or v.get('height') is not None: raise ProxyError('invalid_overlay',400)
            else:
                _integer(v.get('width'),1,640); _integer(v.get('height'),1,640)
                if v['width']*v['height']>65536: raise ProxyError('overlay_too_large',400)
                b64=v['bgra_b64']
                if not isinstance(b64,str) or len(b64)>400000 or not re.fullmatch(r'(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?', b64): raise ProxyError('invalid_base64',400)
                import base64
                try: bitmap=base64.b64decode(b64,validate=True)
                except ValueError: raise ProxyError('invalid_base64',400) from None
                if base64.b64encode(bitmap).decode('ascii')!=b64: raise ProxyError('invalid_base64',400)
                if len(bitmap)!=v['width']*v['height']*4: raise ProxyError('invalid_overlay',400)
        else: raise ProxyError('invalid_request',405)
    elif re.fullmatch(r'sources/[A-Za-z0-9_-]{1,128}(?:/(?:connect|disconnect))?', path):
        expected = 'POST' if path.endswith(('/connect','/disconnect')) else 'DELETE'
        if method != expected: raise ProxyError('invalid_request',405)
        _obj(v)
    elif path == 'cast/passphrase' and method == 'PUT':
        _obj(v, ('passphrase',))
        phrase = v['passphrase']
        if not isinstance(phrase, str) or (phrase and (not 10 <= len(phrase) <= 64
                or any(not 0x21 <= ord(c) <= 0x7e or c in '&?#%' for c in phrase))):
            raise ProxyError('invalid_cast_passphrase',400)
    elif path == 'credentials' and method == 'POST':
        _obj(v, ('credential_ref','secret')); _text(v['credential_ref'],128); _text(v['secret'],4096)
    elif path.startswith('credentials/') and method == 'DELETE':
        reference=path[len('credentials/'):]; _text(reference,128)
        if '/' in reference or '\\' in reference or reference in ('.','..'): raise ProxyError('invalid_request',400)
        _obj(v); path='credentials/'+quote(reference,safe='')
    elif path == 'layout/draft' and method == 'PUT':
        _obj(v, ('name','regions')); _text(v['name'],128)
        if not isinstance(v['regions'],list) or len(v['regions'])>64: raise ProxyError('invalid_request',400)
        ids=set()
        for r in v['regions']:
            _obj(r, ('region_id','source_id','rect','z_order','fit'))
            _text(r['region_id'],128); _text(r['source_id'],identifier=True)
            if r['region_id'] in ids: raise ProxyError('invalid_request',400)
            ids.add(r['region_id']); _integer(r['z_order'],-2**63,2**63-1)
            if r['fit'] not in ('contain','cover','stretch'): raise ProxyError('invalid_request',400)
            rect=r['rect']; _obj(rect, ('x','y','w','h'))
            for k,n in rect.items():
                if type(n) not in (int,float) or not math.isfinite(n) or not 0<=n<=1 or (k in ('w','h') and n==0):
                    raise ProxyError('invalid_request',400)
            if rect['x']+rect['w']>1+1e-9 or rect['y']+rect['h']>1+1e-9: raise ProxyError('invalid_request',400)
    elif path == 'program/select' and method == 'POST':
        _obj(v, ('source_id',), ('request_id',)); _text(v['source_id'],identifier=True); kind='action'
    elif path == 'outputs/bind' and method == 'POST':
        _obj(v, ('role','device_path','alias'))
        if not isinstance(v['role'],str) or v['role'] not in ROLES: raise ProxyError('invalid_request',400)
        _text(v['device_path'],4096); _text(v['alias'])
    elif path.startswith('outputs/bind/') and method == 'DELETE':
        if path[len('outputs/bind/'):] not in ROLES: raise ProxyError('invalid_request',400)
        _obj(v)
    elif path in ('presentation/target','presentation/bind_deck','presentation/prev','presentation/next','presentation/goto','presentation/place') and method == 'POST':
        fields={'target':('backend',),'bind_deck':('deck_id',),'prev':(),'next':(),'goto':('page',),'place':()}
        name=path.split('/')[1]
        _obj(v, fields[name], ('request_id','click') if name=='goto' else (('dpi',) if name=='place' else ('request_id',)))
        if name=='target' and v['backend'] not in ('native','html'): raise ProxyError('invalid_request',400)
        if name=='bind_deck': _text(v['deck_id'],4096)
        if name=='goto':
            _integer(v['page'],1,2**31-1)
            if 'click' in v: _integer(v['click'],0,2**31-1)
        if name=='place' and 'dpi' in v: _integer(v['dpi'],1,960)
        kind='action'
    elif path == 'tv3/window/place' and method == 'POST':
        _obj(v, ('hwnd','pid','thread_id','class_name','mode'))
        if not isinstance(v['hwnd'],str) or not re.fullmatch(r'(?:0[xX][0-9a-fA-F]{1,16}|[0-9]{1,20})',v['hwnd']): raise ProxyError('invalid_request',400)
        _integer(v['pid'],1,2**32-1); _integer(v['thread_id'],1,2**32-1); _text(v['class_name'],256)
        if v['mode'] not in ('maximize','fit'): raise ProxyError('invalid_request',400)
    else: raise ProxyError('invalid_request',404)
    if kind=='action' and path!='presentation/place':
        if 'request_id' not in v: v['request_id']=uuid4().hex
        _text(v['request_id'],identifier=True)
    return '/api/'+path, v, kind


class DirectorOperatorProxy:
    MAX_JSON = 1024*1024
    MAX_PREVIEW = 4*1024*1024

    def __init__(self, director_url, policy, *, timeout_s=2.0, queue_timeout_s=0.5):
        if not re.fullmatch(r'http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}/?',director_url):
            raise ValueError('Director URL must be a fixed loopback HTTP endpoint')
        u=urlsplit(director_url)
        if not u.port or not 1<=u.port<=65535: raise ValueError('Invalid Director port')
        if not math.isfinite(timeout_s) or not 0<timeout_s<=10: raise ValueError('Invalid timeout')
        if not math.isfinite(queue_timeout_s) or not 0<queue_timeout_s<=10: raise ValueError('Invalid queue timeout')
        self.policy=policy
        self.port=u.port
        # Canonical numeric loopback avoids ambient DNS and fixes Host/Origin.
        self.base_url=f'http://127.0.0.1:{self.port}'
        self.timeout_s, self.queue_timeout_s=timeout_s,queue_timeout_s
        self.read_sem=threading.BoundedSemaphore(4)
        self.preview_sem=threading.BoundedSemaphore(2)
        self.control_sem=threading.BoundedSemaphore(4)
        self.disarm_sem=threading.BoundedSemaphore(4)
        self._lanes={name:(getattr(self,name+'_sem'),ThreadPoolExecutor(max_workers=n,thread_name_prefix='operator-'+name))
                     for name,n in (('read',4),('preview',2),('control',4),('disarm',4))}
        self._inflight={}
        self._flight_lock=threading.Lock()
        self._closed=False

    def close(self):
        self._closed=True
        for _,pool in self._lanes.values(): pool.shutdown(wait=False,cancel_futures=True)

    def _session(self,sid,version=None,*,unlocked=True):
        s=self.policy.registry.get_session(sid,touch=False)
        if not s: raise ProxyError('auth_failed',401)
        if version is not None and s.auth_version!=version: raise ProxyError('operator_locked',403)
        if unlocked and not s.director_cookie:
            raise ProxyError('operator_expired' if s.director_state=='expired' else 'operator_locked',403)
        return s

    async def _run(self,lane,work):
        if self._closed: raise ProxyError('director_unreachable',503)
        sem,pool=self._lanes[lane]
        deadline=time.monotonic()+self.queue_timeout_s
        # No unbounded executor queue and no waiting thread per request.
        while not sem.acquire(blocking=False):
            if time.monotonic()>=deadline: raise ProxyError('director_busy',503)
            await asyncio.sleep(.01)
        def worker():
            try: return work()
            finally: sem.release()
        try: future=pool.submit(worker)
        except Exception:
            sem.release(); raise ProxyError('director_unreachable',503) from None
        return await asyncio.shield(asyncio.wrap_future(future))

    def _http(self,method,path,*,cookie=None,payload=None,preview=False):
        headers={'Host':f'127.0.0.1:{self.port}','Origin':self.base_url,
                 'Accept':'image/bmp' if preview else 'application/json','Connection':'close'}
        if cookie: headers['Cookie']='hongwai_director_session='+cookie
        if preview: headers['Accept-Encoding']='gzip'
        body=None
        if payload is not None:
            body=json.dumps(payload,ensure_ascii=False,allow_nan=False).encode('utf-8')
            headers['Content-Type']='application/json'
        conn=HTTPConnection('127.0.0.1',self.port,timeout=self.timeout_s)
        try:
            deadline=time.monotonic()+self.timeout_s
            conn.request(method,path,body=body,headers=headers)
            response=conn.getresponse()
            limit=self.MAX_PREVIEW if preview else self.MAX_JSON
            chunks=[]; total=0
            while True:
                remaining=deadline-time.monotonic()
                if remaining<=0: raise socket.timeout()
                if conn.sock: conn.sock.settimeout(remaining)
                chunk=response.read1(min(65536,limit+1-total))
                if not chunk: break
                chunks.append(chunk); total+=len(chunk)
                if total>limit: raise ProxyError('director_response_too_large',502)
            return response.status,response.getheaders(),b''.join(chunks)
        except ProxyError: raise
        except (TimeoutError,socket.timeout): raise ProxyError('connection_timeout',504) from None
        except ConnectionRefusedError: raise ProxyError('connection_refused',502) from None
        except Exception: raise ProxyError('director_unreachable',502) from None
        finally: conn.close()

    @staticmethod
    def _error_code(body):
        try:
            v=json.loads(body)
            code=v.get('error',v.get('reason')) if isinstance(v,dict) else None
            return code if isinstance(code,str) and code in _MESSAGES else 'director_error'
        except (ValueError,UnicodeError): return 'director_error'

    def _request(self,sid,version,method,path,payload=None,preview=False):
        s=self._session(sid,version)
        try: status,headers,body=self._http(method,path,cookie=s.director_cookie,payload=payload,preview=preview)
        except ProxyError as exc:
            if exc.error['code'] in ('connection_timeout','connection_refused','director_unreachable'):
                self.policy.registry.mark_director_unavailable(sid,version,utc_now())
                if method!='GET': raise ProxyError('director_outcome_unknown',504) from None
            raise
        if status==401:
            self.policy.registry.mark_director_expired(sid,version,utc_now())
            raise ProxyError('operator_expired',403)
        if not 200<=status<300:
            raise ProxyError(self._error_code(body),status if 400<=status<=599 else 502)
        self._session(sid,version)  # Do not publish results after revocation.
        self.policy.registry.mark_director_available(sid,version,utc_now())
        if preview: return headers,body
        try:
            result=json.loads(body)
            if not isinstance(result,(dict,list)): raise ValueError()
            return result
        except (ValueError,UnicodeError): raise ProxyError('director_invalid_response',502) from None

    async def unlock(self,sid,operator_token):
        s=self._session(sid,unlocked=False)
        if not isinstance(operator_token,str) or not 32<=len(operator_token)<=512 or any(ord(c)<32 for c in operator_token):
            raise ProxyError('auth_failed',401)
        def work():
            self._session(sid,s.auth_version,unlocked=False)
            status,headers,_=self._http('POST','/auth/session',payload={'token':operator_token})
            if status in (401,403): raise ProxyError('auth_failed',401)
            if not 200<=status<300: raise ProxyError('director_unreachable',502)
            values=[]
            for name,value in headers:
                if name.lower()=='set-cookie':
                    c=SimpleCookie()
                    try: c.load(value)
                    except Exception: raise ProxyError('director_invalid_response',502) from None
                    if 'hongwai_director_session' in c: values.append(c['hongwai_director_session'].value)
            if len(values)!=1 or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}',values[0]): raise ProxyError('director_invalid_response',502)
            if not self.policy.registry.set_director_cookie_if_version(sid,s.auth_version,values[0],utc_now()):
                self._session(sid,s.auth_version,unlocked=False)
                raise ProxyError('operator_locked',403)
        await self._run('control',work)
        return dict(schema_version=1,operator_state='unlocked',checked_at=utc_now())

    def lock(self,sid):
        self._session(sid,unlocked=False)
        self.policy.registry.lock_director(sid)
        return dict(schema_version=1,operator_state='locked',checked_at=utc_now())

    async def capabilities(self,sid):
        s=self._session(sid,unlocked=False)
        reachable=False
        if s.director_cookie:
            try:
                await self._run('read',lambda:self._request(sid,s.auth_version,'GET','/health'))
                reachable=True
            except ProxyError: pass
        else:
            # A bounded public login-page probe reveals availability, never operator data.
            def probe():
                self._session(sid,s.auth_version,unlocked=False)
                return self._http('GET','/auth')[0]==200
            try: reachable=await self._run('read',probe)
            except ProxyError: pass
        s=self._session(sid,unlocked=False)
        return dict(schema_version=1,mode=self.policy.mode,director_configured=True,
                    director_reachable=reachable,operator_state=s.director_state,checked_at=utc_now())

    async def write(self,sid,method,path,payload):
        upstream,v,kind=validate_write(method,path,payload)
        s=self._session(sid)
        data=await self._run('disarm' if path=='control/disarm' else 'control',
                             lambda:self._request(sid,s.auth_version,method,upstream,v))
        if not isinstance(data,dict): raise ProxyError('director_invalid_response',502)
        if path=='cast/passphrase':
            # Never publish a credential echoed by the upstream response.
            data.pop('passphrase', None)
        if kind=='action':
            if data.get('status') not in ('submitted','completed','failed','unknown') or not isinstance(data.get('action_id'),str):
                raise ProxyError('director_outcome_unknown',502)
            if 'request_id' in v and data.get('request_id')!=v['request_id']: raise ProxyError('director_outcome_unknown',502)
            # Receipt reasons remain stable codes; UI uses the translated companion.
            if data.get('reason'):
                data['error']=translate_director_error(data['reason'])
                data['reason']=data['error']['code']
        return dict(schema_version=1,result_kind=kind,**({'receipt':data} if kind=='action' else {'data':data}),checked_at=utc_now())

    async def hotkeys(self, sid):
        s = self._session(sid)
        data = await self._run('read', lambda: self._request(sid, s.auth_version, 'GET', '/api/hotkeys'))
        if not isinstance(data, dict):
            raise ProxyError('director_invalid_response', 502)
        return data

    async def overlay_bitmap(self,sid,source_id):
        if not isinstance(source_id,str) or not IDENTIFIER.fullmatch(source_id):
            raise ProxyError('invalid_overlay',400)
        s=self._session(sid)
        return await self._run('read',lambda:self._request(sid,s.auth_version,'GET',f'/api/sources/{source_id}/overlay/bitmap'))

    async def overview(self,sid,panels=None):
        names=tuple(sorted(set(panels if panels is not None else PANELS)))
        if not names or any(n not in PANELS for n in names): raise ProxyError('unknown_panel',400)
        s=self._session(sid)
        loop=asyncio.get_running_loop(); key=(id(loop),sid,s.auth_version,names)
        with self._flight_lock:
            task=self._inflight.get(key)
            if task is None:
                task=loop.create_task(self._overview(sid,s.auth_version,names))
                self._inflight[key]=task
                def done(t):
                    with self._flight_lock: self._inflight.pop(key,None)
                    if not t.cancelled(): t.exception()
                task.add_done_callback(done)
        result=await asyncio.shield(task)
        self._session(sid,s.auth_version)
        return deepcopy(result)

    async def _overview(self,sid,version,names):
        started=utc_now()
        # Bracket independent reads with authority identity checks. No cached data
        # is reused across requests or epochs.
        async def read(path):
            return await self._run('read',lambda:self._request(sid,version,'GET',path))
        before=None; after=None
        try: before=await read(PANELS['status'])
        except ProxyError: pass
        async def panel(name):
            try:
                data=await read(PANELS[name])
                return name,dict(data=data,observed_at=utc_now(),stale=False,error=None)
            except ProxyError as exc:
                return name,dict(data=None,observed_at=None,stale=True,error=exc.error)
        values=dict(await asyncio.gather(*(panel(n) for n in names)))
        try: after=await read(PANELS['status'])
        except ProxyError: pass
        epochs={v.get('boot_epoch') for v in (before,after) if isinstance(v,dict) and isinstance(v.get('boot_epoch'),str)}
        status_data=values.get('status',{}).get('data')
        if isinstance(status_data,dict) and isinstance(status_data.get('boot_epoch'),str): epochs.add(status_data['boot_epoch'])
        if len(epochs)>1:
            values={n:dict(data=None,observed_at=None,stale=True,error=translate_director_error('director_restarted')) for n in names}
        current=self._session(sid,version)
        success=sum(p['error'] is None for p in values.values())
        result=dict(schema_version=1,started_at=started,finished_at=utc_now(),boot_epoch=next(iter(epochs)) if len(epochs)==1 else None,
                    operator_state=current.director_state,partial=success<len(names),panels=values)
        status=200 if success else (504 if any(p['error']['code']=='connection_timeout' for p in values.values()) else 502)
        return status,result

    @classmethod
    def _bmp(cls,headers,body,accept_gzip):
        h={k.lower():v for k,v in headers}
        if h.get('content-type','').split(';')[0].strip().lower()!='image/bmp': raise ProxyError('invalid_preview',502)
        encoding=h.get('content-encoding','').strip().lower()
        if len(body)>cls.MAX_PREVIEW: raise ProxyError('director_response_too_large',502)
        plain=body
        if encoding=='gzip':
            try:
                decoder=zlib.decompressobj(16+zlib.MAX_WBITS)
                plain=decoder.decompress(body,cls.MAX_PREVIEW+1)
                if len(plain)>cls.MAX_PREVIEW or decoder.unconsumed_tail: raise ProxyError('director_response_too_large',502)
                if not decoder.eof or decoder.unused_data: raise ProxyError('invalid_preview',502)
            except zlib.error: raise ProxyError('invalid_preview',502) from None
        elif encoding not in ('','identity'): raise ProxyError('invalid_preview',502)
        if len(plain)<54 or plain[:2]!=b'BM': raise ProxyError('invalid_preview',502)
        size,offset,dib=struct.unpack_from('<I4xII',plain,2)
        width,height,planes,bpp,compression=struct.unpack_from('<iiHHI',plain,18)
        if (size!=len(plain) or dib<40 or 14+dib>offset or offset>len(plain) or not 0<width<=8192
                or not 0<abs(height)<=8192 or planes!=1 or bpp not in (24,32) or compression!=0):
            raise ProxyError('invalid_preview',502)
        stride=((width*bpp+31)//32)*4
        if offset+stride*abs(height)>len(plain): raise ProxyError('invalid_preview',502)
        out={'Content-Type':'image/bmp','Cache-Control':'no-store','Vary':'Accept-Encoding'}
        if encoding=='gzip' and accept_gzip:
            out['Content-Encoding']='gzip'; return body,out
        return plain,out

    async def preview(self,sid,tv,accept_gzip=False):
        if tv not in ('tv1','tv2'): raise ProxyError('invalid_request',404)
        s=self._session(sid)
        def work():
            headers,body=self._request(sid,s.auth_version,'GET',f'/api/preview/{tv}.bmp',preview=True)
            return self._bmp(headers,body,accept_gzip)
        return await self._run('preview',work)
