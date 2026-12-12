"""Exercise the real ASGI lifespan on isolated ports without device actions."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import urllib.request
import urllib.error

os.environ.update(HONGWAI_HOST='127.0.0.1', HONGWAI_PORT='35989',
                  HONGWAI_MANUAL_PORT='35988', HONGWAI_PRELOAD_MODELS='0',
                  HONGWAI_AUTO_LISTEN='0', CUDA_VISIBLE_DEVICES='-1',
                  HONGWAI_CONTROL_TOKEN=secrets.token_urlsafe(32))
import uvicorn
from app.main import app, listen_manager, serial_manager, voiceprint_manager

def request(port, path, authenticated=False):
    headers = {'Authorization': 'Bearer '+os.environ['HONGWAI_CONTROL_TOKEN']} if authenticated else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}{path}',headers=headers),timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ''

async def main():
    server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=35989,log_level='warning'))
    task=asyncio.create_task(server.serve())
    try:
        for _ in range(300):
            if server.started: break
            if task.done(): await task; raise RuntimeError('Server exited during startup')
            await asyncio.sleep(.1)
        if not server.started: raise TimeoutError('Startup timeout')
        checks={}
        for port in (35989,35988):
            for path, auth, expected in (('/auth',False,200),('/api/users',False,401),('/api/users',True,200),('/api/listening_status',True,200)):
                status,body=await asyncio.to_thread(request,port,path,auth)
                assert status==expected,(port,path,status)
                checks[f'{port}:{path}:auth={auth}']=status
        status,page=await asyncio.to_thread(request,35989,'/',True)
        assert status==200 and 'id="hk-editor"' in page and '<!-- studio-hotkeys -->' not in page
        assert '/static/js/modules/app-hotkeys.js?' in page
        checks['35989:studio-hotkeys']=status
        assert not listen_manager.is_listening
        assert serial_manager.serial_conn is None
        assert not voiceprint_manager.loaded
        receipt={'passed':True,'checks':checks,'listening':False,'serial_bound':False,'models_loaded':False,'scope':'Real app lifespan and HTTP auth only; no device or inference calls'}
        Path('docs/h0').mkdir(exist_ok=True)
        Path('docs/h0/startup-smoke.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(receipt,ensure_ascii=False))
    finally:
        server.should_exit=True
        await asyncio.wait_for(task,30)

asyncio.run(main())
