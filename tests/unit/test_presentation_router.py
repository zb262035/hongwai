import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.managers.presentation_router import PresentationRouter
from app.api import routes


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.html = Mock(connected=True)
        self.native.get_status.return_value = {'running': True, 'current_slide': 4}
        self.html.get_status.return_value = {'connected': self.html.connected, 'page': 2, 'step': 1}
        for manager in [self.native, self.html]:
            for method in ['goto_state', 'jump_to_page', 'next_step', 'prev_step']:
                getattr(manager, method).return_value = (True, 'sent')
        self.router = PresentationRouter(self.native, self.html)

    def test_unselected_does_not_execute(self):
        self.assertFalse(self.router.execute('next')[0])
        self.native.next_step.assert_not_called()
        self.html.next_step.assert_not_called()

    def test_html_selected_routes_all_actions_and_does_not_call_native(self):
        self.router.select('html')
        for action in ['next', 'prev', 'goto']:
            self.assertTrue(self.router.execute(action, 3, 2)[0])
        self.html.goto_state.assert_called_once_with(3, 2)
        self.native.assert_not_called()
        self.assertEqual(self.native.method_calls, [])

    def test_disconnected_html_never_falls_back(self):
        self.router.select('html')
        self.html.connected = False
        self.html.get_status.return_value = {'connected':False, 'page':None}
        self.assertFalse(self.router.execute('goto', 3)[0])
        self.assertFalse(self.router.get_status()['running'])
        self.assertEqual(self.native.method_calls, [])

    def test_native_selection_does_not_change_when_html_connects(self):
        self.router.select('native')
        self.assertTrue(self.router.execute('goto', 3)[0])
        self.native.jump_to_page.assert_called_once_with(3)
        self.assertEqual(self.html.method_calls, [])

    def test_backend_specific_route_cannot_bypass_selection(self):
        self.router.select('native')
        self.assertFalse(self.router.execute('next', required_backend='html')[0])
        self.assertEqual(self.native.method_calls, [])

    def test_manual_api_and_voice_delegate_to_same_router(self):
        from pathlib import Path
        import ast
        tree = ast.parse(Path('app/managers/listen_manager.py').read_text(encoding='utf-8'))
        method = next(n for c in tree.body if isinstance(c, ast.ClassDef) for n in c.body
                      if isinstance(n, ast.FunctionDef) and n.name == '_ppt_goto')
        scope = {}
        exec(compile(ast.Module(body=[method],type_ignores=[]), '<voice-routing>', 'exec'), scope)
        app = FastAPI(); app.include_router(routes.router)
        managers = {'presentation_router': self.router, 'presentation': Mock(active=False)}
        with patch.dict(routes._managers, managers, clear=True), TestClient(app) as client:
            self.assertEqual(client.post('/api/presentation/target',json={'backend':'html'}).status_code,200)
            for path in ['/api/ppt/next_step','/api/ppt/prev_step']:
                self.assertEqual(client.post(path).json()['status'],'success')
            self.assertEqual(client.post('/api/ppt/jump',json={'page':5}).json()['status'],'success')
            scope['_ppt_goto'](SimpleNamespace(_presentation_router=self.router),6,1)
            self.html.goto_state.assert_any_call(5,0)
            self.html.goto_state.assert_any_call(6,1)
            self.assertEqual(self.native.method_calls,[])
            self.html.connected=False
            self.assertEqual(client.post('/api/ppt/next_step').json()['status'],'error')
            managers['presentation'].on_manual_jump.assert_called_with(None)

    def test_target_cannot_switch_during_follow(self):
        app=FastAPI(); app.include_router(routes.router)
        with patch.dict(routes._managers,{'presentation_router':self.router,'presentation':Mock(active=True)},clear=True), TestClient(app) as client:
            self.assertEqual(client.post('/api/presentation/target',json={'backend':'native'}).status_code,409)
        self.assertIsNone(self.router.get_status()['backend'])


if __name__ == '__main__': unittest.main()
