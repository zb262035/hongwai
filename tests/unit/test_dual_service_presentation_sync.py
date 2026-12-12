"""D4 real Director/STA-worker and WebSocket cross-process regression."""
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from websockets.sync.client import connect
from app.control.director_client import RemoteDirectorClient, RemotePresentationProxy
from app.managers.presentation_manager import PresentationManager
from app.managers.listen_manager import ListenManager

ROOT = Path(__file__).resolve().parents[2]
BINARY = ROOT / 'director-runtime/target/debug/hongwai-director.exe'
if os.environ.get('HONGWAI_TEST_PACKAGED_DIRECTOR') == '1':
    BINARY = ROOT / 'dist/release/HongwaiStudio-App-win-x64/director-runtime/target/release/hongwai-director.exe'
SEGMENTS = [dict(username='speaker', anchor=anchor, page=i, click=0, position=i-1)
            for i, anchor in enumerate(('opening keyword', 'second keyword', 'third keyword', 'fourth keyword'), 1)]


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@unittest.skipUnless(BINARY.is_file(), 'build hongwai-director first')
class DirectorProcessCase(unittest.TestCase):
    def setUp(self):
        context = patch('app.storage.get_tv3_speaker_gate', return_value=False)
        context.start()
        self.addCleanup(context.stop)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / 'data')
        self.addCleanup(self.temp.cleanup)
        self.start_director()
        self.addCleanup(self.stop_child)
        self.patch = patch('app.managers.presentation_manager.storage.get_presentation_segments',
                           side_effect=lambda: [dict(s) for s in SEGMENTS])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def start_director(self):
        port, deck_port = free_port(), free_port()
        while deck_port == port:
            deck_port = free_port()
        self.base = f'http://127.0.0.1:{port}'
        self.origin = f'http://localhost:{deck_port}'
        tokens = {role: secrets.token_hex(32) for role in ('OPERATOR', 'SUPERVISOR', 'RECOGNITION', 'BRIDGE')}
        self.bridge_token = tokens['BRIDGE']
        env = dict(os.environ, **{f'HONGWAI_{role}_TOKEN': token for role, token in tokens.items()})
        self.child = subprocess.Popen([str(BINARY), '--bind', f'127.0.0.1:{port}',
            '--deck-bind', f'127.0.0.1:{deck_port}', '--state-dir', self.temp.name + '/state',
            '--deck-root', self.temp.name + '/decks', '--output-windows', 'off', '--com-mode', 'mock',
            '--receiver-backend', 'mock', '--cast-listen', 'off',
            '--python-exe', sys.executable, '--ack-timeout-ms', '150', '--com-timeout-ms', '150',
            '--exit-on-stdin-eof'], cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(self.child.stdout.readline()), daemon=True).start()
        line = lines.get(timeout=15)
        self.assertTrue(json.loads(line)['ready'])
        self.assertFalse(any(token in line for token in tokens.values()))
        self.operator = RemoteDirectorClient(self.base, tokens['OPERATOR'])
        self.supervisor = RemoteDirectorClient(self.base, tokens['SUPERVISOR'])
        self.client = RemoteDirectorClient(self.base, tokens['RECOGNITION'])
        self.proxy = RemotePresentationProxy(self.client)

    def stop_child(self):
        if self.child.poll() is None:
            self.child.stdin.close()
            try:
                self.child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=5)
        self.assertEqual(self.child.returncode, 0)
        for stream in (self.child.stdout, self.child.stderr):
            stream.close()

    def post(self, path, body=None, supervisor=False):
        return (self.supervisor if supervisor else self.operator)._request('POST', path, body or {})

    def select(self, backend):
        self.assertEqual(self.post('/api/presentation/target', {'backend': backend})['status'], 'completed')
        self.assertEqual(self.post('/api/presentation/bind_deck', {'deck_id': 'demo'})['status'], 'completed')

    def arm(self):
        self.post('/api/control/disarm', supervisor=True)
        rotated = self.post('/api/control/recognition_session/rotate', supervisor=True)
        self.client._token = rotated['recognition_token']
        self.post('/api/control/arm')
        self.post('/api/control/resume', {'target': 'presentation'})

    def manager(self, proxy=None):
        manager = PresentationManager()
        manager._presentation_router = proxy or self.proxy
        manager._ensure_poller = lambda: None  # deterministic explicit production poll ticks
        self.assertTrue(manager.start()[0])
        self.addCleanup(manager.stop)
        return manager

    def listener(self, manager):
        listener = ListenManager.__new__(ListenManager)
        listener._presentation_manager = manager
        listener._presentation_router = self.proxy
        listener._cached_fence = None
        listener._cached_fence_lock = threading.Lock()
        listener.refresh_fence_cache()
        listener.log = Mock()
        listener.add_emit_log = Mock()
        return listener

    def hit(self, manager, listener, index):
        segment = manager.handle_live_text(SEGMENTS[index]['anchor'], commit=False)
        self.assertIsNotNone(segment)
        listener._handle_live_anchor((segment, listener._freeze_capture()))


class DualServicePresentationSync(DirectorProcessCase):
    def test_native_completed_manual_jump_and_recognition_restart(self):
        self.select('native')
        self.arm()
        manager = self.manager()
        listener = self.listener(manager)
        self.hit(manager, listener, 0)
        self.assertEqual(self.proxy._last_receipt['status'], 'completed')
        self.assertEqual(manager._progress, 0)
        self.assertEqual(self.proxy._last_receipt['observed_state']['deck_id'], 'demo')
        self.assertTrue(self.proxy.execute('next')[0])
        self.assertTrue(self.proxy.execute('prev')[0])
        before = self.proxy.get_status()
        self.assertEqual(self.post('/api/presentation/goto', {'page': 4})['status'], 'completed')
        manager._poll_once()
        self.assertEqual(manager._deck_page, 4)
        self.assertEqual(manager._progress, 2)
        self.assertIsNone(manager.handle_live_text(SEGMENTS[1]['anchor'], commit=False))
        self.assertIsNone(manager.handle_live_text(SEGMENTS[2]['anchor'], commit=False))
        self.assertFalse(manager.sync_from_observation(before))
        self.assertFalse(manager.sync_from_observation({'director_unreachable': True}))
        self.assertEqual(manager._deck_page, 4)
        self.arm()
        restarted = self.manager(RemotePresentationProxy(self.client))
        self.assertEqual(restarted._deck_page, 4)
        self.assertEqual(restarted._progress, 2)

    def test_rejected_anchor_immediately_observes_operator_jump(self):
        self.select('native')
        self.arm()
        manager = self.manager()
        listener = self.listener(manager)
        segment = manager.handle_live_text(SEGMENTS[0]['anchor'], commit=False)
        self.assertIsNotNone(segment)
        fence = self.client.fetch_fence()
        meta = {key: fence[key] for key in ('boot_epoch', 'recognition_session_id', 'fence_id')}
        meta['expected_generation'] = fence['target_generations']['presentation']
        self.assertEqual(self.post('/api/presentation/goto', {'page': 4})['status'], 'completed')
        manager.commit_hit = Mock(wraps=manager.commit_hit)
        listener._handle_live_anchor((segment, meta))
        self.assertEqual(self.proxy._last_receipt['status'], 'rejected')
        manager.commit_hit.assert_not_called()
        self.assertEqual(manager._deck_page, 4)
        self.assertEqual(manager._progress, 2)

    def test_confirmed_rewind_rearms_keyword_through_director(self):
        self.select('native')
        self.arm()
        manager = self.manager()
        listener = self.listener(manager)
        self.hit(manager, listener, 1)
        self.assertEqual((manager._deck_page, manager._progress), (2, 1))
        old_page = self.proxy.get_status()

        self.assertEqual(self.post('/api/presentation/goto', {'page': 1})['status'], 'completed')
        manager._poll_once()
        # The opening at (1, 0) has been reached. Only later steps rearm.
        self.assertEqual((manager._deck_page, manager._progress), (1, 0))
        self.assertIsNone(manager.handle_live_text(SEGMENTS[0]['anchor'], commit=False))
        self.assertFalse(manager.sync_from_observation(old_page))
        self.arm()
        listener.refresh_fence_cache()

        self.hit(manager, listener, 1)
        self.assertEqual(self.proxy._last_receipt['status'], 'completed')
        self.assertEqual((manager._deck_page, manager._progress), (2, 1))

    def test_unknown_delayed_ack_and_manual_preemption(self):
        with connect(self.base.replace('http:', 'ws:') + '/ws/ppt_bridge', origin=self.origin, proxy=None) as ws:
            ws.send(json.dumps({'type': 'auth', 'token': self.bridge_token}))
            self.assertEqual(json.loads(ws.recv(timeout=2))['type'], 'auth_ok')
            ws.send(json.dumps({'type': 'hello', 'deck_id': 'demo', 'page': 1, 'step': 0, 'state_seq': 1}))
            deadline = time.monotonic() + 2
            self.select('html')
            while self.proxy.get_status().get('page') != 1:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.arm()
            manager = self.manager()
            listener = self.listener(manager)
            commit = Mock(wraps=manager.commit_hit)
            manager.commit_hit = commit
            outcomes = []
            execute = self.proxy.execute
            def record_execute(*args, **kwargs):
                outcome = execute(*args, **kwargs)
                outcomes.append(outcome)
                return outcome
            self.proxy.execute = record_execute
            self.hit(manager, listener, 0)  # no ACK: real transport timeout
            self.assertEqual(outcomes, [(False, 'ack_timeout')])
            command = json.loads(ws.recv(timeout=2))
            self.assertEqual(self.proxy._last_receipt['status'], 'unknown')
            commit.assert_not_called()
            self.assertEqual(manager._progress, -1)
            self.assertIsNotNone(manager.handle_live_text(SEGMENTS[0]['anchor'], commit=False))
            result = queue.Queue()
            thread = threading.Thread(target=lambda: result.put(self.post('/api/presentation/goto', {'page': 4})))
            thread.start()
            manual = json.loads(ws.recv(timeout=2))
            ws.send(json.dumps({'type': 'ack', 'action_id': manual['action_id'], 'ok': True,
                               'deck_id': 'demo', 'page': 4, 'step': 0, 'state_seq': 3}))
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result.get(timeout=1)['status'], 'completed')
            # Old ACK arrives after the operator jump. Its older state_seq must not regress observation.
            ws.send(json.dumps({'type': 'ack', 'action_id': command['action_id'], 'ok': True,
                               'deck_id': 'demo', 'page': 1, 'step': 0, 'state_seq': 2}))
            manager._poll_once()
            self.assertEqual(manager._deck_page, 4)
            self.assertEqual(manager._progress, 2)
            commit.assert_not_called()
            for index in (1, 2):
                self.assertIsNone(manager.handle_live_text(SEGMENTS[index]['anchor'], commit=False))
            # Failed/rejected execution also resyncs immediately through ListenManager.
            self.arm()
            restart = self.manager()
            self.assertEqual(restart._deck_page, 4)
            self.assertEqual(restart._progress, 2)


if __name__ == '__main__':
    unittest.main()
