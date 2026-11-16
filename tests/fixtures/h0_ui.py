"""Local browser fixture: real auth/routes/target UI, fake devices; no model imports."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from app.control_access import AccessPolicy, ControlAccessMiddleware
from app.managers.presentation_router import PresentationRouter
from app.api import routes

class Device:
    connected=True
    def get_status(self):return {'running':True,'connected':True,'page':1,'current_slide':1,'step':0}
    def next_step(self):return True,'sent'
    def prev_step(self):return True,'sent'
    def goto_state(self,*args):return True,'sent'
    def jump_to_page(self,*args):return True,'sent'

app=FastAPI()
routes._managers.clear()
routes._managers['presentation_router']=PresentationRouter(Device(),Device())
app.include_router(routes.router)
app.mount('/static',StaticFiles(directory=Path(__file__).resolve().parents[2]/'static'))
@app.get('/')
def index():
    return HTMLResponse('<!doctype html><meta charset="utf-8"><title>H0 simulated UI</title><body><h1>模拟设备验证</h1><script src="/static/js/presentation-target.js"></script></body>')
policy=AccessPolicy(['http://127.0.0.1:35991'])
policy.initialize('h0-test-only-not-a-production-token-000001')
app.add_middleware(ControlAccessMiddleware,policy=policy)
if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=35991,access_log=False)
