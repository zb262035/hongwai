"""Pinned loopback TLS against an isolated Director, mock STA, no hardware."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import threading
import unittest
import time
from unittest.mock import Mock, patch

from websockets.sync.client import connect
from app.control.director_client import DirectorUnavailable
from app.control.speaker_video import SpeakerVideoController
from tests.unit.test_dual_service_presentation_sync import DirectorProcessCase, free_port
from tests.unit.test_hotkey_panel import CHROME, ROOT

CLIENT = Path(__file__).resolve().parents[1] / 'hotkey-client/bin/Release/net8.0-windows/HotkeyClientChecks.exe'


class Sender:
    def __init__(self, pairing):
        self.id = pairing['device_id']
        self.port = pairing['port']
        self.key = pairing['secret']
        self.pin = pairing['fingerprint']
        self.seq = 0
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()

    def send(self, path, data=None, extra=None, status=200):
        if not self.connection or not self.connection.sock:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            c = self.connection = http.client.HTTPSConnection('127.0.0.1', self.port,
                                                                context=ctx, timeout=3)
            c.connect()
            if hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest() != self.pin:
                c.close()
                raise ValueError('pin_mismatch')
        headers = {'Authorization': 'Bearer ' + self.key, 'X-Hotkey-Device': self.id,
                   'Content-Type': 'application/json', **(extra or {})}
        payload = json.dumps(data).encode() if isinstance(data, dict) else data
        self.connection.request('POST' if data is not None else 'GET', path, payload, headers)
        r = self.connection.getresponse()
        result = json.loads(r.read())
        if r.status != status:
            raise AssertionError(f'{path} expected HTTP {status}, got {r.status}, {result.get("error")}')
        return result

    def press(self, action, source_id=None, state=None):
        state = state or self.send('/hk/v1/state')
        self.seq += 1
        data = dict(device_id=self.id, request_id=secrets.token_hex(16), seq=self.seq,
                    boot_epoch=state['boot_epoch'], issued_ms=state['server_ms'],
                    version=state['version'], binding_id=action, action=action)
        if source_id:
            data.update(source_id=source_id, expected_manual_generation=state['program_manual_generation'])
        return data


class HotkeyIngress(DirectorProcessCase):
    def setUp(self):
        super().setUp()
        self.path = '/api/hotkeys'
        self.action = '/hk/v1/action'
        self.port = free_port()
        self.listener_config = dict(enabled=True, bind_ip='127.0.0.1', port=self.port)
        self.assertFalse(self.status()['active'])
        self.operator._request('PUT', self.path+'/listener', self.listener_config)
        for name in ('alice', 'bob'):
            self.post('/api/sources', {'source_id': name, 'alias': name, 'endpoint': {'host':'sender'}})
        self.bindings = [dict(id=action, action=action, modifiers=3, vk=65+i)
                         for i, action in enumerate(('select_source', 'step_next', 'step_prev',
                                                     'pause_auto', 'resume_auto'))]
        self.bindings[0]['source_id'] = 'bob'
        self.sender = self.pair('alice')

    def pair(self, name):
        device = dict(name=name, source_id=name, allowed_ip=None)
        pair = self.post(self.path+'/devices', device)
        sender = Sender(pair)
        self.addCleanup(sender.close)
        self.assertEqual(sender.send('/hk/v1/config')['bindings'], [])
        device.update(device_id=sender.id, version=1, bindings=self.bindings)
        self.operator._request('PUT', self.path+'/devices', device)
        return sender

    def status(self):
        return self.operator._request('GET', self.path)

    def test_cookie_desk_pairs_configures_and_leaves_rust_manual_control_running(self):
        from fastapi.testclient import TestClient
        from app.control_access import AccessPolicy
        from app.control.director_operator_proxy import DirectorOperatorProxy
        from tests.unit.test_director_operator_proxy import app_for, ORIGIN
        policy = AccessPolicy([ORIGIN])
        token = secrets.token_hex(32)
        policy.initialize(token)
        policy.mode = 'stack'
        policy.director_proxy = DirectorOperatorProxy(self.base, policy)
        self.addCleanup(policy.director_proxy.close)
        headers = {'Origin': ORIGIN}
        with TestClient(app_for(policy)) as desk:
            auth = desk.post('/auth/session',json={'token':token,'operator_token':self.operator._token}, headers=headers)
            self.assertEqual(auth.status_code,200)
            api = '/api/director/hotkeys'
            config = dict(name='讲台 B',source_id='bob',allowed_ip='127.0.0.1')
            paired = desk.post(api+'/devices',json=config,headers=headers)
            self.assertEqual(paired.status_code,200)
            self.assertEqual(paired.headers['Cache-Control'],'no-store')
            second = Sender(paired.json()['data'])
            self.addCleanup(second.close)
            config.update(device_id=second.id, version=1, bindings=self.bindings)
            self.assertEqual(desk.put(api+'/devices',json=config,headers=headers).json()['data']['version'],2)
            conflict = desk.put(api+'/devices',json=config,headers=headers)
            self.assertEqual(conflict.json()['error']['code'],'config_changed')
            second.send(self.action,second.press('pause_auto'))
            status = desk.get(api,headers={'Sec-Fetch-Site':'same-origin'})
            self.assertEqual(status.json()['events'][0]['name'],'讲台 B')
            self.assertNotIn(second.key, status.text)
            self.assertTrue(desk.post(api+'/resume',json={},headers=headers).json()['data']['resumed'])
            self.assertFalse(self.operator._request('GET','/api/control/status')['targets']['program']['locked'])
            self.assertEqual(desk.post('/api/director/lock',json={},headers=headers).status_code,200)
            self.assertEqual(desk.get(api,headers={'Sec-Fetch-Site':'same-origin'}).status_code,403)
        policy.director_proxy.close()
        # The hotkey path and the built-in operator desk do not call the Python adapter.
        self.assertEqual(second.send(self.action,second.press('select_source','bob'))['status'],'completed')
        summary = self.operator._request('GET','/api/control/status')['hotkeys']
        self.assertEqual(summary['latest']['name'],'讲台 B')
        self.assertEqual(summary['total'],2)
        self.assertNotIn(second.key,json.dumps(summary))

    def test_real_watch_invalidates_prompt_debounce_on_same_speaker_cut(self):
        self.select('native')
        self.arm()
        listener = self.listener(self.manager())
        # The mock receiver has no video frames. Only stub the final program proposal.
        target = Mock()
        target.submit_proposal.return_value = {'status':'completed'}
        controller = SpeakerVideoController(director_client=target)
        listener._speaker_video_controller = controller
        prior = listener.refresh_fence_cache()
        wake, stop = threading.Event(), threading.Event()
        watcher = threading.Thread(target=listener._watch_control_changes, args=(self.client,stop,wake), daemon=True)
        def switch(fence):
            return controller.trigger_prompt_switch('alice','看大屏幕',audio_id=secrets.token_hex(8),
                                                    ended_at=time.monotonic(),frozen_fence=fence)
        with patch('app.storage.get_auto_video_mode',return_value='live'), patch(
                'app.storage.get_speaker_video_binding',return_value={'source_id':'alice','enabled':True}):
            self.assertEqual(switch(prior)['action'],'completed')
            self.assertEqual(switch(prior)['action'],'debounced')
            watcher.start()
            try:
                s=self.sender
                self.assertEqual(s.send(self.action,s.press('select_source','bob'))['status'],'completed')
                self.assertTrue(wake.wait(2),'watch notification did not wake the refresher')
                self.assertIsNone(listener._capture_control_fence())
                self.assertEqual(switch(prior)['reason'],'stale_generation')
                fresh = listener.refresh_fence_cache()
                self.assertGreater(fresh['target_generations']['program'],prior['target_generations']['program'])
                self.assertEqual(switch(fresh)['action'],'completed')
                self.assertEqual(switch(prior)['reason'],'stale_generation')
                self.assertEqual(target.submit_proposal.call_count,2)
            finally:
                stop.set()
                watcher.join(3)
                self.assertFalse(watcher.is_alive())

    def test_permissions_pin_config_report_and_no_secret_disclosure(self):
        s = self.sender
        self.assertTrue(self.status()['active'])
        for client in (self.client, self.supervisor):
            with self.assertRaises(DirectorUnavailable):
                client._request('GET', self.path)
        for ip in ('0.0.0.0', '255.255.255.255'):
            with self.assertRaises(DirectorUnavailable):
                self.operator._request('PUT', self.path+'/listener', dict(self.listener_config,bind_ip=ip))
        cfg = s.send('/hk/v1/config')
        self.assertEqual(cfg['bindings'], self.bindings)
        keys = [dict(id=b['id'], registered=i!=0, error=0 if i else 1409)
                for i,b in enumerate(self.bindings)]
        report = dict(boot_epoch=cfg['boot_epoch'], version=cfg['version'], keys=keys)
        s.send('/hk/v1/registration_report', report)
        self.assertEqual(self.status()['devices'][0]['registered'], keys)
        self.assertNotIn(s.key, json.dumps(self.status()))
        encrypted = (Path(self.temp.name)/'state'/'hotkeys.dpapi.json').read_text()
        self.assertNotIn(s.key, encrypted)
        self.assertNotIn('alice', encrypted)
        s.send('/api/control/arm', {}, status=404)
        s.send('/hk/v1/state?x=1', status=404)
        s.send('/hk/v1/state', extra={'Origin':'https://invalid.example'}, status=400)
        s.send('/hk/v1/config', extra={'Authorization':'Bearer '+'0'*64}, status=403)
        s.pin = '0'*64
        with self.assertRaisesRegex(ValueError,'pin_mismatch'):
            s.send('/hk/v1/config')

    def test_conditional_selection_two_devices_replay_and_revocation(self):
        a, b = self.sender, self.pair('bob')
        presses = [s.press('select_source', 'bob') for s in (a,b)]
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda pair: pair[0].send(self.action, pair[1]),
                                       zip((a,b), presses)))
        self.assertEqual(sorted(r['reason'] for r in results), ['completed', 'stale_view'])
        self.assertEqual(a.send(self.action, presses[0]), results[0])
        self.assertEqual(a.send('/hk/v1/state', extra={'X-Hotkey-Request': presses[0]['request_id']})['receipt'], results[0])
        self.assertEqual(a.send(self.action, dict(presses[0],seq=3), status=409)['error'], 'request_id_conflict')
        self.assertEqual(a.send(self.action, dict(presses[0],request_id='new'),status=409)['error'], 'stale_sequence')
        self.assertEqual(a.send('/hk/v1/state')['program_manual_generation'],1)
        self.assertEqual(len(self.status()['events']),2)
        self.post(self.path+'/revoke',dict(device_id=a.id))
        a.send('/hk/v1/state',status=403)
        self.assertEqual(b.send('/hk/v1/state')['program_manual_generation'],1)

    def test_device_scope_ttl_and_operator_pause(self):
        s = self.sender
        command = s.press('pause_auto')
        s.send(self.action,dict(command,target='ir'),status=400)
        dup = json.dumps(command).replace('{','{"seq": 100,',1).encode()
        s.send(self.action,dup,status=400)
        s.send(self.action,dict(command,boot_epoch='old'),status=409)
        self.assertEqual(s.send(self.action,dict(command,action='step_prev'))['reason'],'binding_mismatch')
        stale = s.press('pause_auto')
        time.sleep(1.01)
        self.assertEqual(s.send(self.action,stale)['status'],'unknown')
        self.post('/api/control/lock',{'target':'program'})
        self.assertEqual(s.send(self.action,s.press('pause_auto'))['status'],'completed')
        state = self.operator._request('GET','/api/control/status')
        self.assertTrue(state['targets']['presentation']['locks']['hotkey_pause'])
        self.assertFalse(state['targets']['ir']['locked'])
        other = self.pair('bob')
        other.send(self.action,other.press('resume_auto'))
        state = self.operator._request('GET','/api/control/status')
        self.assertTrue(state['targets']['program']['locked'])
        self.assertFalse(state['targets']['presentation']['locked'])
        self.assertFalse(state['armed'])

    def test_native_exactly_once_without_recognition_process(self):
        self.select('native')
        s=self.sender
        step = s.press('step_next')
        first = s.send(self.action,step)
        self.assertEqual(first['status'],'completed')
        self.assertEqual(s.send(self.action,step),first)
        self.assertEqual(self.proxy.get_status()['page'],2)
        self.assertEqual(s.send(self.action,s.press('step_prev'))['status'],'completed')
        self.assertEqual(self.proxy.get_status()['page'],1)
        self.assertNotIn('observed_state', first)

    @unittest.skipUnless(CLIENT.is_file(), 'build tests/hotkey-client first')
    def test_windows_client_pins_registers_refreshes_and_fails_closed(self):
        self.select('native')
        s=self.sender
        pairing=dict(device_id=s.id,secret=s.key,fingerprint=s.pin,host='127.0.0.1',port=s.port)
        args=dict(cwd=self.temp.name,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,
                  creationflags=subprocess.CREATE_NO_WINDOW)
        wrong=subprocess.run([str(CLIENT)],input=json.dumps(dict(pairing,fingerprint='0'*64))+'\n',
                             timeout=10,**args)
        self.assertNotEqual(wrong.returncode,0)
        self.assertEqual(wrong.stderr.strip(),'sync')
        with subprocess.Popen([str(CLIENT)],stdin=subprocess.PIPE,**args) as runner:
            try:
                def exchange(value, expected):
                    runner.stdin.write(value+'\n')
                    runner.stdin.flush()
                    with ThreadPoolExecutor(1) as workers:
                        result=workers.submit(runner.stdout.readline)
                        try:
                            reply=result.result(timeout=8)
                        except TimeoutError:
                            runner.kill()
                            raise
                    if not reply:
                        runner.wait(timeout=3)
                        # The harness only reports a fixed phase code. Keep credentials out of failures.
                        phase = runner.stderr.readline().strip()
                        safe_phase = phase if phase in ('registration', 'conflict', 'release', 'sync', 'step', 'cut',
                                                       'refresh', 'revoke', 'after_revoke', 'old_event', 'disconnect',
                                                       'resume', 'stale_after_sleep', 'catch_up', 'reconnect') else 'other'
                        events = [(e['action'], e['status'], e['reason']) for e in self.status()['events']]
                        self.fail(f'client exited during {safe_phase}, receipts {events}')
                    self.assertEqual(reply.strip(),expected)
                exchange(json.dumps(pairing),'ready')
                self.assertEqual(self.proxy.get_status()['page'],2)
                self.assertEqual(len(self.status()['devices'][0]['registered']),5)
                exchange('suspend','awake')
                self.operator._request('PUT',self.path+'/listener',dict(self.listener_config,enabled=False))
                exchange('disconnect','offline')
                self.operator._request('PUT',self.path+'/listener',self.listener_config)
                exchange('reconnect','online')
                self.assertEqual(self.proxy.get_status()['page'],3)
                self.assertEqual(len(self.status()['events']),3)
                device=dict(name='alice',source_id='alice',device_id=s.id,version=2,bindings=[])
                self.operator._request('PUT',self.path+'/devices',device)
                exchange('edit','updated')
                self.post(self.path+'/revoke',dict(device_id=s.id))
                exchange('revoke','ok')
                self.assertEqual(runner.wait(timeout=3),0)
            finally:
                if runner.poll() is None:
                    runner.kill()

    def test_restart_preserves_certificate_and_pairing_but_discards_old_epoch(self):
        s=self.sender
        saved=s.press('step_next')
        s.close()
        self.stop_child()
        self.start_director()
        self.assertTrue(self.status()['active'])
        self.assertEqual(s.send('/hk/v1/config')['bindings'],self.bindings)
        self.assertEqual(s.send(self.action,saved,status=409)['error'],'stale_boot_epoch')
        self.operator._request('PUT',self.path+'/listener',dict(self.listener_config,enabled=False))
        self.assertFalse(self.status()['active'])
        s.close()
        with self.assertRaises(OSError):
            s.send('/hk/v1/state')

    def test_device_edit_invalidates_old_keys_and_enforces_ip(self):
        s=self.sender
        old=s.press('step_next')
        device=dict(name='alice',source_id='alice',device_id=s.id,version=2,bindings=self.bindings)
        with self.assertRaises(DirectorUnavailable):
            self.operator._request('PUT',self.path+'/devices',dict(device,bindings=self.bindings*2))
        self.operator._request('PUT',self.path+'/devices',device)
        self.assertEqual(s.send(self.action,old)['reason'],'config_changed')
        self.operator._request('PUT',self.path+'/devices',dict(device,version=3,allowed_ip='192.168.1.2'))
        s.send('/hk/v1/config',status=403)

    def test_queued_press_is_cancelled_by_revocation(self):
        s=self.sender
        with connect(self.base.replace('http:', 'ws:') + '/ws/ppt_bridge', origin=self.origin, proxy=None) as ws:
            ws.send(json.dumps({'type':'auth','token':self.bridge_token}))
            self.assertEqual(json.loads(ws.recv(timeout=2))['type'],'auth_ok')
            self.select('html')
            ws.send(json.dumps(dict(type='hello',deck_id='demo',page=1,step=0,state_seq=1,supports_steps=True)))
            deadline = time.monotonic()+2
            while not self.proxy.get_status().get('supports_steps'):
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.01)
            press=s.press('step_next')
            with ThreadPoolExecutor(2) as pool:
                owner=pool.submit(self.post,'/api/presentation/next')
                first=json.loads(ws.recv(timeout=2))
                queued=pool.submit(s.send,self.action,press)
                while True:
                    receipts=self.operator._request('GET','/api/control/status')['receipts']
                    if any(r['status']=='accepted' and r['request_id'].startswith('hk-') for r in receipts):
                        break
                    self.assertLess(time.monotonic(),deadline)
                self.post(self.path+'/revoke',dict(device_id=s.id))
                self.assertEqual(queued.result()['reason'],'device_revoked')
                self.assertEqual(owner.result()['status'],'unknown')
                self.assertEqual(first['action'],'next')
            with self.assertRaises(TimeoutError):
                ws.recv(timeout=.1)

    @unittest.skipUnless(CHROME.is_file(), 'requires an isolated Chromium test profile')
    def test_real_html_animation_round_trip_in_offline_browser(self):
        """Exercise the real deck origin, bundled JS, WS proof and TLS without a display."""
        self.select('html')
        deck = Path(self.temp.name)/'decks'/'demo'
        deck.mkdir(parents=True, exist_ok=True)
        sample = (ROOT/'templates/html_test.html').read_text(encoding='utf-8')
        start = sample.index('<script src="/static/ppt-bridge.js')
        end = sample.index('</script>', start)+len('</script>')
        (deck/'index.html').write_text(sample[:start]+'<script src="setup.js"></script>'
                                      '<script src="bridge.js"></script>'+sample[end:],encoding='utf-8')
        (deck/'bridge.js').write_bytes((ROOT/'static/ppt-bridge.js').read_bytes())
        # Only the temporary mock's dedicated WS credential, never an operator/control token.
        # Remove the bootstrap as soon as the disposable browser has authenticated.
        setup = deck/'setup.js'
        setup.write_text('window.PPT_BRIDGE_DECK_ID="demo";window.PPT_BRIDGE_TOKEN='
                         +json.dumps(self.bridge_token)+';window.PPT_BRIDGE_URL='
                         +json.dumps(self.base.replace('http:', 'ws:')+'/ws/ppt_bridge')+';'
                         'const step = window.__pptStep;'
                         'window.__pptStep = async dir => {await new Promise(r=>setTimeout(r,10));step(dir);};',
                         encoding='utf-8')
        profile = Path(self.temp.name)/'isolated-profile'
        with subprocess.Popen([str(CHROME),'--headless=new','--no-first-run','--disable-extensions',
                               '--disable-background-networking','--disable-sync','--disable-gpu',
                               '--no-default-browser-check','--disable-component-update','--disable-default-apps',
                               '--user-data-dir='+str(profile),
                               self.origin.replace('localhost','127.0.0.1')+'/decks/demo/index.html'],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as browser:
            try:
                limit = time.monotonic()+10
                while not self.proxy.get_status().get('supports_steps'):
                    self.assertIsNone(browser.poll(), 'headless test browser closed')
                    self.assertLess(time.monotonic(),limit,'waiting for the real HTML bridge')
                    time.sleep(.04)
                setup.unlink()
                for action, expected in (('step_next',(1,1)), ('step_next',(1,2)), ('step_next',(2,0)),
                                         ('step_prev',(1,2)), ('step_prev',(1,1))):
                    receipt = self.sender.send(self.action,self.sender.press(action))
                    self.assertEqual(receipt['status'],'completed',receipt.get('reason'))
                    observation = self.proxy.get_status()
                    self.assertEqual((observation['page'],observation['step']), expected)
                # Drive the keyword-only production timeline on the same real deck.
                self.arm()
                cues = [dict(username=name, anchor=anchor, page=1, click=click, position=0)
                        for name, anchor, click in [('a','first animation',1), ('b','second animation',2)]]
                with patch('app.managers.presentation_manager.storage.get_presentation_segments',
                           side_effect=lambda: [dict(c) for c in cues]):
                    manager = self.manager()
                    listener = self.listener(manager)
                    cue = manager.handle_live_text('second animation', commit=False)
                    self.assertIsNotNone(cue)
                    listener._handle_live_anchor((cue, listener._freeze_capture()))
                    self.assertEqual((manager._deck_page, manager._deck_step, manager._progress),(1,2,1))
                    back = self.sender.send(self.action, self.sender.press('step_prev'))
                    self.assertEqual(back['status'], 'completed')
                    listener.refresh_fence_cache()
                    manager._poll_once()
                    self.assertEqual((manager._deck_page, manager._deck_step, manager._progress),(1,1,0))
                    self.assertIsNone(manager.commit_hit(1, cue))
                    self.assertIsNone(manager.handle_live_text('first animation', commit=False))
                    again = manager.handle_live_text('second animation', commit=False)
                    self.assertIsNotNone(again)
                    listener._handle_live_anchor((again, listener._freeze_capture()))
                    self.assertEqual((manager._deck_page, manager._deck_step, manager._progress),(1,2,1))
            finally:
                setup.unlink(missing_ok=True)
                if browser.poll() is None:
                    browser.terminate()
                    browser.wait(timeout=8)

    def test_html_requires_step_capability_and_ack(self):
        s = self.sender
        with connect(self.base.replace('http:', 'ws:') + '/ws/ppt_bridge', origin=self.origin, proxy=None) as ws:
            ws.send(json.dumps({'type':'auth','token':self.bridge_token}))
            self.assertEqual(json.loads(ws.recv(timeout=2))['type'],'auth_ok')
            self.select('html')
            msg = dict(type='hello',deck_id='demo',page=1,step=0,state_seq=1)
            ws.send(json.dumps(msg))
            deadline = time.monotonic()+2
            while self.proxy.get_status().get('page')!=1:
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.01)
            self.assertEqual(s.send(self.action,s.press('step_next'))['reason'],'step_unsupported')
            msg.update(type='status',supports_steps=True,state_seq=2)
            ws.send(json.dumps(msg))
            while not self.proxy.get_status().get('supports_steps'):
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.01)
            with ThreadPoolExecutor(1) as pool:
                task=pool.submit(s.send,self.action,s.press('step_next'))
                command=json.loads(ws.recv(timeout=2))
                self.assertTrue(command['require_steps'])
                self.assertEqual(command['action'],'next')
                ws.send(json.dumps(dict(msg,type='ack',ok=True,action_id=command['action_id'],
                                        state_seq=3,step=1)))
                self.assertEqual(task.result()['status'],'completed')
            self.assertEqual(self.proxy.get_status()['step'],1)
            with ThreadPoolExecutor(1) as pool:
                task=pool.submit(s.send,self.action,s.press('step_next'))
                command=json.loads(ws.recv(timeout=2))
                ws.send(json.dumps(dict(msg,type='ack',ok=True,action_id=command['action_id'],
                                        state_seq=4,step=None)))
                result=task.result()
                self.assertEqual((result['status'],result['reason']),('unknown','step_unconfirmed'))
            self.assertEqual(s.send(self.action,s.press('step_prev'))['status'],'unknown')
