"""F1: real Director plus real Recognition crash isolation, without hardware."""
import io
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
                                       TokenRedactingFilter, NoRedirect, default_binary, main, format_operator_tty_banner)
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

    def test_cast_environment_and_bundled_ffmpeg(self):
        stack = self.stack()
        values = dict(HONGWAI_CAST_FFMPEG='custom-ffmpeg.exe', HONGWAI_CAST_LISTEN='127.0.0.1:21118', HONGWAI_OUTPUT_FPS='60')
        with patch.dict('os.environ', values):
            for key, value in values.items():
                self.assertEqual(stack._env(False)[key], value)
                self.assertNotIn(key, stack._env(True))
        bundled = ROOT/'dist/cast-tools/ffmpeg.exe'
        for exists, override in ((False, False), (True, False), (True, True)):
            with self.subTest(exists=exists, override=override), \
                 patch.dict('os.environ', values if override else {}, clear=True), \
                 patch.object(Path, 'is_file', return_value=exists), \
                 patch.object(stack, '_spawn') as spawn, \
                 patch.object(stack, '_wait_ready', side_effect=RuntimeError('stop before readiness')), \
                 patch.object(stack, 'stop'):
                stack.director_proc = None
                with self.assertRaises(RuntimeError): stack.start()
                args = spawn.call_args.args[0]
                self.assertEqual('--cast-ffmpeg' in args, exists and not override)
                if exists and not override:
                    self.assertEqual(args[args.index('--cast-ffmpeg')+1], str(bundled.absolute()))
        stack.director_proc = None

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

    def test_memory_banner_and_rotation_log(self):
        stack = self.stack()
        initial = set(stack.config.tokens.values())
        info = json.loads(format_operator_tty_banner(stack.config).split(': ', 1)[1])
        self.assertEqual(set(info), {'director_url', 'recognition_url', 'deck_url',
                                   'operator_token', 'control_token', 'bridge_token'})
        for role in ('operator', 'control', 'bridge'):
            self.assertEqual(info[role+'_token'], stack.config.tokens[role])
        for role in ('supervisor', 'recognition'):
            self.assertNotIn(stack.config.tokens[role], format_operator_tty_banner(stack.config))
        rotated = 'rotated-' + 'z'*40
        with patch.object(stack, '_http', return_value={'recognition_token': rotated}):
            stack.rotate_recognition_session()
        stack.log.info('child credentials %s', list(initial | {rotated}))
        stack.stop()
        contents = (stack.config.log_dir/'supervisor.log').read_text()
        for token in initial | {rotated}:
            self.assertNotIn(token, contents)
        self.assertIn('[REDACTED]', contents)
        self.assertEqual([p.name for p in self.root.rglob('*') if p.is_file()], ['supervisor.log'])

    def test_stdin_cli_and_fresh_internal_tokens(self):
        supplied = {r: r + 'x'*40 for r in ('operator', 'control', 'bridge')}
        configs = []
        real_config = StackConfig
        def capture(**kwargs):
            config = real_config(**kwargs)
            configs.append(config)
            return config
        for payload in (supplied, supplied, {}):
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))), \
                 patch('sys.stdout', io.StringIO()) as output, \
                 patch('scripts.run_director_stack.StackConfig', side_effect=capture):
                self.assertEqual(main(['--tokens-from-stdin', '--check-only']), 0)
                for token in configs[-1].tokens.values():
                    self.assertNotIn(token, output.getvalue())
        for role, token in supplied.items():
            self.assertEqual(configs[0].tokens[role], token)
        for role in ('supervisor', 'recognition'):
            self.assertNotEqual(configs[0].tokens[role], configs[1].tokens[role])

    def test_stdin_byte_bound_and_tty_only_delivery(self):
        payload = json.dumps({'operator': 'x'*32}).encode()
        stream = Mock()
        stream.buffer.read.return_value = payload + b' '*(4096-len(payload))
        with patch('sys.stdin', stream), patch('sys.stdout', io.StringIO()):
            self.assertEqual(main(['--tokens-from-stdin', '--check-only']), 0)
        stream.buffer.read.assert_called_once_with(4097)
        # A multibyte value is bounded by bytes, not Unicode character count.
        oversized = json.dumps({'operator': '\u754c'*1400}, ensure_ascii=False).encode()
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(oversized))), \
             patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            main(['--tokens-from-stdin'])
        for tty in (False, True):
            output = io.StringIO()
            output.isatty = lambda: tty
            supervisor = Mock(running=False)
            with patch('sys.stdout', output), \
                 patch('scripts.run_director_stack.DirectorStackSupervisor', return_value=supervisor), \
                 patch('scripts.run_director_stack.format_operator_tty_banner', return_value='memory banner') as banner:
                self.assertEqual(main([]), 1)
                self.assertEqual(banner.call_count, int(tty))
                self.assertEqual(output.getvalue(), 'memory banner' if tty else '')
                supervisor.stop.assert_called_once()

    def test_stdin_rejects_invalid_inputs_before_start(self):
        payloads = [b' ' * 4097, b'{', b'[]', b'null', b'\xff']
        for role, value in [('unknown', 'x'*40), ('supervisor', 'x'*40),
                            ('recognition', 'x'*40), ('operator', 123),
                            ('operator', 'x'*31), ('control', 'x'*32+'\r'),
                            ('bridge', 'x'*32+'\n')]:
            payloads.append(json.dumps({role: value}).encode())
        for payload in payloads:
            with self.subTest(payload_length=len(payload)), \
                 patch('sys.stdin', io.TextIOWrapper(io.BytesIO(payload))), \
                 patch('sys.stderr', io.StringIO()), \
                 patch('scripts.run_director_stack.DirectorStackSupervisor') as supervisor:
                with self.assertRaises(SystemExit) as caught:
                    main(['--tokens-from-stdin'])
                self.assertEqual(caught.exception.code, 2)
                supervisor.assert_not_called()

    def test_no_disk_credential_interfaces(self):
        source = (ROOT/'scripts/run_director_stack.py').read_text(encoding='utf-8')
        for removed in ('session_token_file', 'input_token_file', '--session-token-file',
                        '--input-token-file', '_write_session_tokens', '_restrict_acl',
                        'write_text(', 'write_bytes(', 'json.dump(', 'os.open('):
            self.assertNotIn(removed, source)
        for flag in ('--session-token-file', '--input-token-file'):
            with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
                main([flag, 'unused'])
        for kwargs in ({'max_consecutive_restart_failures': 0}, {'liveness_failure_threshold': 0},
                       {'liveness_interval_s': float('nan')}, {'liveness_interval_s': 0}):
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

    def test_director_exit_default_still_stops_stack(self):
        stack = self.stack()
        self.assertFalse(stack.config.restart_director)
        stack.running = stack.healthy = True
        stack.director_proc = Mock()
        stack.director_proc.poll.return_value = 1
        stack.rec_proc = Mock()
        with patch.object(stack, '_start_director') as start, patch.object(stack, '_terminate') as terminate:
            stack._monitor_loop()
            start.assert_not_called()
            terminate.assert_called_once_with(stack.rec_proc)
        self.assertFalse(stack.running)
        stack.director_proc = stack.rec_proc = None

    def test_director_recovery_restarts_both_in_safe_order(self):
        stack = self.stack(restart_director=True, director_restart_backoff_s=.001)
        stack.running = stack.healthy = True
        stack.director_proc = Mock()
        stack.director_proc.poll.return_value = 1
        stack.rec_proc = Mock()
        events = []
        def recovered():
            events.append('recognition')
            stack.director_proc.poll.return_value = None
            stack._stop.set()
        with patch.object(stack, '_terminate', side_effect=lambda p: events.append('stop-rec' if p is stack.rec_proc else 'stop-director')), \
             patch.object(stack, '_start_director', side_effect=lambda: events.append('director-ready')), \
             patch.object(stack, 'disarm_director', side_effect=lambda: events.append('disarm')), \
             patch.object(stack, 'rotate_recognition_session', side_effect=lambda: events.append('rotate')), \
             patch.object(stack, '_start_recognition', side_effect=recovered):
            stack._monitor_loop()
        self.assertEqual(events, ['stop-rec', 'stop-director', 'director-ready', 'disarm', 'rotate', 'recognition'])
        self.assertTrue(stack.healthy)
        self.assertEqual(stack.director_restarts, 1)
        stack.director_proc = stack.rec_proc = None

    def test_director_recovery_limit_stops_recognition(self):
        stack = self.stack(restart_director=True, director_restart_backoff_s=.001)
        stack.running = stack.healthy = True
        stack.director_proc = Mock()
        stack.director_proc.poll.return_value = 1
        stack.rec_proc = Mock()
        with patch.object(stack, '_terminate'), \
             patch.object(stack, '_start_director', side_effect=RuntimeError('startup failed')) as start:
            stack._monitor_loop()
            self.assertEqual(start.call_count, 5)
        self.assertFalse(stack.healthy)
        self.assertFalse(stack.running)
        stack.director_proc = stack.rec_proc = None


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
        # Real recognition process, isolated SQLite database for offline fault injection.
        spawn = self.stack._spawn
        def isolated_spawn(args, recognition=False):
            if recognition:
                code = ("import runpy; from app import storage; storage.DB_PATH = "
                        + repr(str(root / 'recognition.db'))
                        + "; runpy.run_module('app.main', run_name='__main__')")
                args = [str(self.config.python_exe), '-c', code]
            return spawn(args, recognition)
        context = patch.object(self.stack, '_spawn', side_effect=isolated_spawn)
        context.start()
        self.addCleanup(context.stop)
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
        return dict(request_id=name, utterance_id=name, evidence_id='evidence:' + name,
            target='presentation', source='auto', action_kind='goto',
            desired_state={'page': 4}, ttl_ms=5000, capture_age_ms=0,
            boot_epoch=fence['boot_epoch'], recognition_session_id=fence['recognition_session_id'],
            fence_id=fence['fence_id'], expected_generation=fence['target_generations']['presentation'])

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
        from tests.unit.test_hotkey_ingress import Sender, free_port
        self.call('/api/hotkeys/listener', dict(enabled=True,bind_ip='127.0.0.1',port=free_port()), 'PUT')
        device = dict(name='presenter',source_id='src-a',allowed_ip='127.0.0.1')
        sender = Sender(self.call('/api/hotkeys/devices',device))
        self.addCleanup(sender.close)
        keys = [dict(id='select_source',action='select_source',vk=70,modifiers=3,source_id='src-b'),
                dict(id='step_next',action='step_next',vk=71,modifiers=3)]
        self.call('/api/hotkeys/devices',dict(device,device_id=sender.id,version=1,bindings=keys),'PUT')
        self.call('/api/control/arm', {})
        self.call('/api/control/lock', {'target': 'layout'})
        old_fence = self.recognition.fetch_fence()
        old_pid = stack.rec_proc.pid
        director_pid = stack.director_proc.pid
        hotkey_press = sender.press('select_source','src-b')
        crashed = stack.rec_proc
        crashed.kill()
        crashed.wait(timeout=3)
        latencies = {}
        for key in ('select_source','step_next'):
            started = time.perf_counter()
            press = hotkey_press if key == 'select_source' else sender.press(key)
            receipt = sender.send('/hk/v1/action',press)
            latencies[key] = (time.perf_counter()-started)*1000
            self.assertEqual(receipt['status'],'completed',receipt.get('reason'))
            self.assertLess(latencies[key],1000)
            self.assertEqual(stack.director_proc.pid,director_pid)
        during = self.call('/api/control/status',method='GET')
        self.assertEqual(during['targets']['program']['observed_state']['source_id'],'src-b')
        self.assertEqual(during['hotkeys']['latest']['action'],'step_next')
        self.assertEqual(self.call('/api/observations/presentation',method='GET')['page'],2)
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
        self.assertEqual(len(self.call('/api/hotkeys',method='GET')['events']),2)
        self.assertEqual(sender.send('/hk/v1/state')['last_seq'],2)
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
        from app.control.director_client import DirectorUnavailable
        with self.assertRaisesRegex(DirectorUnavailable, 'director_http_403'):
            self.recognition.submit_proposal(self.proposal(old_fence, 'old-session'))
        # The mock COM worker can acknowledge a fresh automatic command.
        # The mock receiver only opens sessions and does not produce video frames.
        self.call('/api/control/resume', {'target': 'presentation'})
        fresh = self.recognition.fetch_fence()
        accepted = self.recognition.submit_proposal(self.proposal(fresh, 'fresh-session'))
        self.assertEqual(accepted['status'], 'completed', accepted.get('reason'))
        all_tokens = initial_tokens | set(self.config.tokens.values())
        stack.log.info('Intentional redaction audit: %s', list(all_tokens))
        stack.stop()
        files = list(self.config.log_dir.rglob('*'))
        self.assertTrue(any(p.is_file() for p in files))
        for path in files:
            if path.is_file():
                contents = path.read_bytes()
                self.assertFalse(sender.key.encode() in contents, 'Hotkey secret leaked into log')
                for token in all_tokens:
                    self.assertFalse(token.encode() in contents, 'Secret leaked into log')


if __name__ == '__main__':
    unittest.main()
