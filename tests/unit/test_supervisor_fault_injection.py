"""F1: real Director plus real Recognition crash isolation, without hardware."""
import json
import logging
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from urllib import request, error

from scripts.run_director_stack import (ROOT, StackConfig, DirectorStackSupervisor,
                                       TokenRedactingFilter, NoRedirect, default_binary)
from app.control.director_client import RemoteDirectorClient


class RedactionTests(unittest.TestCase):
    def test_tokens_in_messages_arguments_and_exceptions(self):
        tokens = {r: r + '-secret-' + 'a'*40 for r in ('operator', 'supervisor', 'recognition', 'bridge', 'control')}
        filt = TokenRedactingFilter(tokens)
        for token in tokens.values():
            for msg, args in [('Bearer ' + token, ()), ('credential=%s', (token,)), ('%(credential)s', ({'credential': token},))]:
                record = logging.LogRecord('test', logging.INFO, '', 1, msg, args, None)
                self.assertTrue(filt.filter(record))
                self.assertNotIn(token, record.getMessage())
                self.assertIn('[REDACTED]', record.getMessage())
            try:
                raise ValueError('Bearer ' + token)
            except ValueError:
                record = logging.LogRecord('test', logging.ERROR, '', 1, 'failure', (), sys.exc_info())
            filt.filter(record)
            formatted = logging.Formatter().format(record)
            self.assertNotIn(token, formatted)
            self.assertIn('[REDACTED]', formatted)


@unittest.skipUnless(default_binary().is_file(), 'hongwai-director.exe is not built')
class SupervisorFaultInjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='f1-', dir=ROOT/'data')
        self.addCleanup(self.temp.cleanup)
        # Hold all sockets together to guarantee distinct ephemeral ports.
        sockets = [socket.socket() for _ in range(4)]
        try:
            for sock in sockets:
                sock.bind(('127.0.0.1', 0))
            ports = [sock.getsockname()[1] for sock in sockets]
        finally:
            for sock in sockets:
                sock.close()
        root = Path(self.temp.name)
        self.config = StackConfig(output_windows='hidden', director_port=ports[0], deck_port=ports[1], recognition_port=ports[2],
            manual_port=ports[3], state_dir=root/'state', deck_root=root/'decks', log_dir=root/'logs',
            com_mode='mock', preload_models=False, restart_backoff_s=.1)
        self.stack = DirectorStackSupervisor(self.config)
        self.addCleanup(self.stack.stop)
        self.stack.start()
        base = f'http://127.0.0.1:{ports[0]}'
        self.operator = RemoteDirectorClient(base, self.config.tokens['operator'])
        self.recognition = RemoteDirectorClient(base, self.config.tokens['recognition'])

    def call(self, path, body=None, method='POST'):
        return self.operator._request(method, path, body)

    def wait_for(self, predicate, timeout=60):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertTrue(self.stack.healthy, 'Supervisor became unhealthy')
            self.assertLess(time.monotonic(), deadline, 'Recovery deadline exceeded')
            time.sleep(.03)

    def guarded_endpoint(self):
        req = request.Request(f'http://127.0.0.1:{self.config.recognition_port}/api/ppt/next_step',
            data=b'{}', method='POST', headers={'Authorization': 'Bearer ' + self.config.tokens['control'],
                                             'Content-Type': 'application/json'})
        with self.assertRaises(error.HTTPError) as caught:
            request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=2)
        self.assertEqual(caught.exception.code, 503)
        caught.exception.close()

    def proposal(self, fence, name):
        return dict(request_id=name, target='program', source='auto', action_kind='select_source',
            desired_state={'source_id': 'src-a'}, ttl_ms=5000, capture_age_ms=0,
            boot_epoch=fence['boot_epoch'], recognition_session_id=fence['recognition_session_id'],
            fence_id=fence['fence_id'], expected_generation=fence['target_generations']['program'])

    def test_real_dual_process_fault_injection(self):
        stack = self.stack
        self.assertIsNone(stack.director_proc.poll())
        self.assertIsNone(stack.rec_proc.poll())
        self.assertTrue(stack.director_liveness())
        self.assertTrue(stack.director_readiness())
        self.assertTrue(stack.recognition_ready())
        env = stack._env(True)
        for role in ('operator', 'supervisor', 'bridge'):
            self.assertNotIn(f'HONGWAI_{role.upper()}_TOKEN', env)
        self.assertEqual(env['HONGWAI_MODE'], 'stack')
        self.guarded_endpoint()
        for source in ('src-a', 'src-b'):
            self.call('/api/sources', {'source_id': source, 'alias': source,
                'endpoint': {'host': source, 'remote_display': 0}})
            self.call(f'/api/sources/{source}/connect', {})
        layout = {'name': 'single', 'regions': [{'region_id': 'region-1', 'source_id': 'src-a',
            'rect': {'x': 0., 'y': 0., 'w': 1., 'h': 1.}, 'z_order': 0, 'fit': 'contain'}]}
        self.call('/api/layout/draft', layout, 'PUT')
        self.call('/api/layout/apply', {})
        for path, body in [('/api/presentation/target', {'backend': 'native'}),
                           ('/api/presentation/bind_deck', {'deck_id': 'demo'})]:
            self.assertEqual(self.call(path, body)['status'], 'completed')
        prior = self.call('/api/program/select', {'request_id': 'prior-manual', 'source_id': 'src-a'})
        self.call('/api/control/arm', {})
        self.call('/api/control/lock', {'target': 'layout'})
        old_fence = self.recognition.fetch_fence()
        old_pid = stack.rec_proc.pid
        director_pid = stack.director_proc.pid
        stack.rec_proc.kill()
        latencies = {}
        for name, path, body in [('TV2 switch', '/api/program/select', {'request_id': 'during-fault', 'source_id': 'src-b'}),
                                 ('TV3 goto', '/api/presentation/goto', {'page': 3})]:
            started = time.perf_counter()
            receipt = self.call(path, body)
            latencies[name] = (time.perf_counter()-started)*1000
            self.assertEqual(receipt['status'], 'completed')
            self.assertLess(latencies[name], 1000)
            self.assertEqual(stack.director_proc.pid, director_pid)
        started = time.perf_counter()
        req = request.Request(self.operator.base_url+'/api/preview/tv1.bmp',
                              headers={'Authorization': 'Bearer '+self.config.tokens['operator']})
        with request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=1) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.read().startswith(b'BM'))
        latencies['TV1 preview'] = (time.perf_counter()-started)*1000
        self.assertLess(latencies['TV1 preview'], 1000)
        print('\nF1 Director manual latencies (ms): ' + json.dumps({k: round(v, 2) for k, v in latencies.items()}), flush=True)
        self.wait_for(lambda: stack.recognition_restarts >= 1 and stack.rec_proc.pid != old_pid
                      and stack.rec_proc.poll() is None and stack.recognition_ready())
        self.assertEqual(stack.director_proc.pid, director_pid)
        self.assertIsNone(stack.director_proc.poll())
        self.guarded_endpoint()
        state = self.call('/api/control/status', method='GET')
        self.assertFalse(state['armed'])
        self.assertTrue(state['targets']['layout']['locked'])
        self.assertNotEqual(state['recognition_session_id'], old_fence['recognition_session_id'])
        self.assertEqual(self.operator.get_action_receipt(prior['action_id']), prior)
        self.call('/api/control/arm', {})
        self.recognition._token = self.config.tokens['recognition']
        rejected = self.recognition.submit_proposal(self.proposal(old_fence, 'old-session'))
        self.assertEqual(rejected['status'], 'rejected')
        self.assertIn(rejected['reason'], ('session_mismatch', 'stale_generation', 'stale_recognition_session'))
        self.call('/api/control/resume', {'target': 'program'})
        fresh = self.recognition.fetch_fence()
        accepted = self.recognition.submit_proposal(self.proposal(fresh, 'fresh-session'))
        self.assertEqual(accepted['status'], 'completed')
        stack.log.info('Intentional redaction audit: %s', list(self.config.tokens.values()))
        stack.stop()
        files = list(self.config.log_dir.rglob('*'))
        self.assertTrue(any(p.is_file() for p in files))
        for path in files:
            if path.is_file():
                contents = path.read_bytes()
                for token in self.config.tokens.values():
                    self.assertFalse(token.encode() in contents, 'Secret leaked into log')


if __name__ == '__main__':
    unittest.main()
