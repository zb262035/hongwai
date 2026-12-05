"""F1: real Director plus real Recognition crash isolation, without hardware."""
import json
import logging
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib import request, error

from scripts.run_director_stack import (ROOT, StackConfig, DirectorStackSupervisor,
                                       TokenRedactingFilter, NoRedirect, default_binary)
from app.control.director_client import RemoteDirectorClient


class RedactionTests(unittest.TestCase):
    def test_dynamic_token(self):
        filt = TokenRedactingFilter([])
        filt.add_token('rotated-' + 'x'*40)
        self.assertEqual(filt.scrub('rotated-' + 'x'*40), '[REDACTED]')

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


class SupervisorUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT/'data')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def stack(self, **kwargs):
        stack = DirectorStackSupervisor(StackConfig(log_dir=self.root/'logs', **kwargs))
        self.addCleanup(stack.stop)
        return stack

    def test_rustdesk_paths_and_environment(self):
        with patch.dict('os.environ', {}, clear=True):
            for fields in ({}, {'rustdesk_dll': self.root/'receiver.dll'},
                           {'rustdesk_profile_dir': self.root/'profile'}):
                with self.assertRaises(ValueError):
                    StackConfig(receiver_backend='rustdesk', **fields)
            for protected in ('C:/hongwai', 'C:/hongwai-next-rustdesk'):
                for name in ('rustdesk_dll', 'rustdesk_profile_dir'):
                    fields = dict(rustdesk_dll=self.root/'receiver.dll', rustdesk_profile_dir=self.root/'profile')
                    fields[name] = Path(protected)/'bad'
                    with self.assertRaises(ValueError):
                        StackConfig(receiver_backend='rustdesk', **fields)
            with patch.dict('os.environ', HONGWAI_RUSTDESK_DLL=str(self.root/'receiver.dll'),
                            HONGWAI_RUSTDESK_PROFILE_DIR=str(self.root/'profile')):
                stack = self.stack(receiver_backend='rustdesk')
                for name in ('DLL', 'PROFILE_DIR'):
                    key = 'HONGWAI_RUSTDESK_' + name
                    self.assertEqual(stack._env(False)[key], str(getattr(stack.config, 'rustdesk_' + name.lower())))
                    self.assertNotIn(key, stack._env(True))

    def test_session_delivery_and_rotation_log(self):
        path = self.root/'session.json'
        stack = self.stack(session_token_file=path)
        stack._write_session_token_file()
        info = json.loads(path.read_text())
        self.assertEqual(set(info), {'director_url', 'recognition_url', 'deck_url',
                                   'operator_token', 'control_token', 'bridge_token'})
        for role in ('operator', 'control', 'bridge'):
            self.assertEqual(info[role+'_token'], stack.config.tokens[role])
        rotated = 'rotated-' + 'z'*40
        with patch.object(stack, '_http', return_value={'recognition_token': rotated}):
            stack.rotate_recognition_session()
        stack.log.info('child credential %s', rotated)
        stack.stop()
        self.assertFalse(path.exists())
        contents = (stack.config.log_dir/'supervisor.log').read_text()
        self.assertNotIn(rotated, contents)
        self.assertIn('[REDACTED]', contents)

    def test_input_tokens_and_config_validation(self):
        path = self.root/'input.json'
        supplied = {r: r + 'x'*40 for r in ('operator', 'control', 'bridge')}
        path.write_text(json.dumps(supplied))
        config = StackConfig(input_token_file=path)
        for role, token in supplied.items():
            self.assertEqual(config.tokens[role], token)
        for kwargs in ({'max_consecutive_restart_failures': 0}, {'liveness_failure_threshold': 0},
                       {'liveness_interval_s': float('nan')}, {'liveness_interval_s': 0},
                       {'session_token_file': Path('C:/hongwai/session.json')}):
            with self.assertRaises(ValueError):
                StackConfig(**kwargs)

    def run_monitor(self, hung=False, exhaust=False):
        stack = self.stack(liveness_interval_s=.001, liveness_failure_threshold=2,
                           restart_backoff_s=.001, max_consecutive_restart_failures=2)
        stack.running = stack.healthy = True
        stack.director_proc = Mock()
        stack.director_proc.poll.return_value = None
        stack.rec_proc = Mock()
        stack.rec_proc.poll.return_value = None if hung else 1
        events = []
        def start():
            events.append('start')
            if events.count('start') == 1 or exhaust:
                raise RuntimeError('transient')
            stack._stop.set()
        with patch.object(stack, 'recognition_ready', return_value=False) as probe, \
             patch.object(stack, 'disarm_director', side_effect=lambda: events.append('disarm')), \
             patch.object(stack, 'rotate_recognition_session', side_effect=lambda: events.append('rotate')), \
             patch.object(stack, '_terminate', side_effect=lambda p: events.append('kill')), \
             patch.object(stack, '_start_recognition', side_effect=start):
            stack._monitor_loop()
            if hung:
                self.assertEqual(probe.call_count, 2)
        stack.director_proc = stack.rec_proc = None
        self.assertEqual(events.count('start'), 2)
        self.assertEqual(events[:4], ['disarm', 'rotate', 'kill', 'start'])
        self.assertEqual(stack.healthy, not exhaust)
        self.assertEqual(events.count('disarm'), 2)

    def test_transient_restart_recovers(self):
        self.run_monitor()

    def test_hung_recognition_restarts(self):
        self.run_monitor(hung=True)

    def test_restart_failures_bounded(self):
        self.run_monitor(exhaust=True)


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
        self.initial_tokens = set(self.config.tokens.values())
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
        initial_tokens = self.initial_tokens | set(self.config.tokens.values())
        old_token = self.config.tokens['recognition']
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
        for method, path, body in [('GET', '/api/control/fence', None),
                                   ('POST', '/api/proposals', self.proposal(old_fence, 'revoked-token'))]:
            req = request.Request(self.operator.base_url + path, method=method,
                data=json.dumps(body).encode() if body else None,
                headers={'Authorization': 'Bearer ' + old_token, 'Content-Type': 'application/json'})
            with self.assertRaises(error.HTTPError) as caught:
                request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=2)
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
        self.call('/api/control/arm', {})
        self.recognition._token = self.config.tokens['recognition']
        rejected = self.recognition.submit_proposal(self.proposal(old_fence, 'old-session'))
        self.assertEqual(rejected['status'], 'rejected')
        self.assertIn(rejected['reason'], ('session_mismatch', 'stale_generation', 'stale_recognition_session'))
        self.call('/api/control/resume', {'target': 'program'})
        fresh = self.recognition.fetch_fence()
        accepted = self.recognition.submit_proposal(self.proposal(fresh, 'fresh-session'))
        self.assertEqual(accepted['status'], 'completed')
        all_tokens = initial_tokens | set(self.config.tokens.values())
        stack.log.info('Intentional redaction audit: %s', list(all_tokens))
        stack.stop()
        files = list(self.config.log_dir.rglob('*'))
        self.assertTrue(any(p.is_file() for p in files))
        for path in files:
            if path.is_file():
                contents = path.read_bytes()
                for token in all_tokens:
                    self.assertFalse(token.encode() in contents, 'Secret leaked into log')


if __name__ == '__main__':
    unittest.main()
