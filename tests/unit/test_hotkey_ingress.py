"""Pinned loopback TLS against an isolated Director, mock STA, no hardware."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import unittest
import time

from websockets.sync.client import connect
from app.control.director_client import DirectorUnavailable
from tests.unit.test_dual_service_presentation_sync import DirectorProcessCase, free_port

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
            self.assertEqual(s.send(self.action,s.press('step_prev'))['status'],'unknown')
