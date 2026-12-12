"""Explicit same-origin operator endpoints; no generic reverse-proxy route."""
import json
import re

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from app.control_access import SECURITY_HEADERS, utc_now
from app.control.director_operator_proxy import ProxyError, translate_director_error


router=APIRouter(prefix='/api/director',tags=['导播工作台'])


def _access(request):
    policy=getattr(request.app.state,'control_access',None)
    if not policy or request.scope.get('hongwai_auth_kind')!='cookie':
        raise ProxyError('operator_locked',403)
    sid=request.scope.get('hongwai_session_id')
    if not policy.registry.get_session(sid,touch=False): raise ProxyError('auth_failed',401)
    return policy,sid


def _proxy(request):
    policy,sid=_access(request)
    if policy.mode!='stack' or policy.director_proxy is None:
        raise ProxyError('director_not_configured',503)
    return policy.director_proxy,sid


def _response(value,status=200):
    return JSONResponse(value,status_code=status,headers=SECURITY_HEADERS)


def _error(exc):
    return _response({'schema_version':1,'error':exc.error},exc.status_code)


async def _body(request,limit=65536):
    if request.url.query: raise ProxyError('invalid_request',400)
    if request.headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
        # Body-free actions may be posted without a content type.
        if request.headers.get('content-type'): raise ProxyError('invalid_request',400)
    body=bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body)>limit: raise ProxyError('invalid_request',413)
    if not body: return {}
    if request.headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
        raise ProxyError('invalid_request',400)
    def unique_pairs(pairs):
        obj={}
        for key,value in pairs:
            if key in obj: raise ValueError()
            obj[key]=value
        return obj
    try:
        value=json.loads(body,object_pairs_hook=unique_pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError,UnicodeError,RecursionError): raise ProxyError('invalid_request',400) from None
    if not isinstance(value,dict): raise ProxyError('invalid_request',400)
    return value


@router.get('/capabilities')
async def capabilities(request:Request):
    try:
        policy,sid=_access(request)
        if request.url.query: raise ProxyError('invalid_request',400)
        if policy.mode!='stack' or not policy.director_proxy:
            s=policy.registry.get_session(sid,touch=False)
            return _response(dict(schema_version=1,mode=policy.mode,director_configured=False,
                                  director_reachable=False,operator_state=s.director_state,checked_at=utc_now()))
        return _response(await policy.director_proxy.capabilities(sid))
    except ProxyError as exc: return _error(exc)


@router.post('/unlock')
async def unlock(request:Request):
    try:
        proxy,sid=_proxy(request)
        body=await _body(request,2048)
        if set(body)!={'operator_token'}: raise ProxyError('invalid_request',400)
        return _response(await proxy.unlock(sid,body['operator_token']))
    except ProxyError as exc: return _error(exc)


@router.post('/lock')
async def lock(request:Request):
    try:
        policy,sid=_access(request)
        if await _body(request): raise ProxyError('invalid_request',400)
        policy.registry.lock_director(sid)
        return _response(dict(schema_version=1,operator_state='locked',checked_at=utc_now()))
    except ProxyError as exc: return _error(exc)


@router.get('/overview')
async def overview(request:Request):
    try:
        proxy,sid=_proxy(request)
        pairs=list(request.query_params.multi_items())
        if any(k!='panels' for k,_ in pairs) or len(pairs)>1: raise ProxyError('invalid_request',400)
        raw=request.query_params.get('panels')
        if raw is not None and len(raw)>512: raise ProxyError('invalid_request',400)
        status,result=await proxy.overview(sid,raw.split(',') if raw is not None else None)
        return _response(result,status)
    except ProxyError as exc: return _error(exc)


def _accepts_gzip(value):
    for entry in value.split(','):
        bits=entry.strip().split(';')
        if bits[0].strip().lower()!='gzip': continue
        quality=1.0
        try:
            for part in bits[1:]:
                key,sep,val=part.strip().partition('=')
                if key.lower()=='q': quality=float(val) if sep else 0.0
            return 0<quality<=1
        except ValueError: return False
    return False


async def _preview(request,tv):
    try:
        proxy,sid=_proxy(request)
        if request.url.query: raise ProxyError('invalid_request',400)
        body,headers=await proxy.preview(sid,tv,_accepts_gzip(request.headers.get('accept-encoding','')))
        return Response(body,headers=headers)
    except ProxyError as exc: return _error(exc)


@router.get('/preview/tv1.bmp')
async def preview_tv1(request:Request): return await _preview(request,'tv1')


@router.get('/preview/tv2.bmp')
async def preview_tv2(request:Request): return await _preview(request,'tv2')


@router.get('/hotkeys')
async def hotkeys(request:Request):
    try:
        proxy,sid=_proxy(request)
        if request.url.query: raise ProxyError('invalid_request',400)
        return _response(await proxy.hotkeys(sid))
    except ProxyError as exc: return _error(exc)


async def _write(request,path):
    try:
        proxy,sid=_proxy(request)
        return _response(await proxy.write(sid,request.method,path,await _body(request)))
    except ProxyError as exc: return _error(exc)


# Each registration is a fixed method/path pair. Dynamic identifiers are validated
# before URL construction and cannot select an arbitrary upstream endpoint.
def _fixed_handler(path):
    async def handler(request:Request): return await _write(request,path)
    handler.__name__='director_'+path.replace('/','_')
    return handler


for _method,_path in (
    ('POST','control/disarm'),('POST','control/arm'),('POST','control/lock'),
    ('POST','control/resume'),('POST','control/override'),('POST','sources'),
    ('PUT','cast/passphrase'),('POST','credentials'),('PUT','layout/draft'),('POST','layout/apply'),
    ('POST','layout/discard'),('POST','program/select'),('POST','outputs/bind'),
    ('POST','presentation/target'),('POST','presentation/bind_deck'),
    ('POST','presentation/prev'),('POST','presentation/next'),
    ('POST','presentation/goto'),('POST','presentation/place'),
    ('POST','tv3/window/place'),('POST','tv3/window/restore'),
    ('PUT','hotkeys/listener'),('POST','hotkeys/devices'),('PUT','hotkeys/devices'),
    ('POST','hotkeys/revoke'),('POST','hotkeys/resume'),
):
    router.add_api_route('/'+_path,_fixed_handler(_path),methods=[_method])


@router.post('/sources/{source_id}/connect')
async def source_connect(source_id:str,request:Request):
    return await _write(request,'sources/'+source_id+'/connect')


@router.post('/sources/{source_id}/disconnect')
async def source_disconnect(source_id:str,request:Request):
    return await _write(request,'sources/'+source_id+'/disconnect')


@router.put('/sources/{source_id}')
async def source_update(source_id:str,request:Request):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',source_id):
        return _error(ProxyError('invalid_request',400))
    return await _write(request,'sources/'+source_id)


@router.delete('/sources/{source_id}')
async def source_delete(source_id:str,request:Request):
    return await _write(request,'sources/'+source_id)


@router.delete('/credentials/{credential_ref}')
async def credential_delete(credential_ref:str,request:Request):
    return await _write(request,'credentials/'+credential_ref)


@router.delete('/outputs/bind/{role}')
async def output_unbind(role:str,request:Request):
    return await _write(request,'outputs/bind/'+role)


@router.put('/sources/{source_id}/overlay')
async def source_overlay_put(source_id:str,request:Request):
    try:
        proxy,sid=_proxy(request)
        return _response(await proxy.write(sid,'PUT','sources/'+source_id+'/overlay',await _body(request,limit=524288)))
    except ProxyError as exc: return _error(exc)


@router.delete('/sources/{source_id}/overlay')
async def source_overlay_delete(source_id:str,request:Request):
    return await _write(request,'sources/'+source_id+'/overlay')


@router.get('/sources/{source_id}/overlay/bitmap')
async def source_overlay_bitmap(source_id:str,request:Request):
    try:
        proxy,sid=_proxy(request)
        if request.url.query: raise ProxyError('invalid_request',400)
        return _response(await proxy.overlay_bitmap(sid,source_id))
    except ProxyError as exc: return _error(exc)
