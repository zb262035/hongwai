"""Offline safety regressions. No hardware, model loading or live database."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.managers.serial_manager import SerialManager
from app.config import SERIAL_WRITE_TIMEOUT_S


class SerialSafetyTests(unittest.TestCase):
    def test_bind_sets_finite_write_timeout(self):
        with patch('app.managers.serial_manager.serial.Serial') as factory:
            self.assertTrue(SerialManager().bind('FAKE')[0])
            self.assertEqual(factory.call_args.kwargs['write_timeout'], SERIAL_WRITE_TIMEOUT_S)
            self.assertGreater(SERIAL_WRITE_TIMEOUT_S, 0)

    def test_full_write_succeeds_once(self):
        manager = SerialManager()
        manager.serial_conn = Mock(is_open=True)
        manager.serial_conn.write.return_value = 2
        self.assertTrue(manager.send_hex('0102')[0])
        manager.serial_conn.write.assert_called_once_with(b'\x01\x02')

    def test_partial_write_is_unknown_and_disconnects_without_retry(self):
        manager = SerialManager()
        port = manager.serial_conn = Mock(is_open=True)
        manager.current_port = 'FAKE'
        port.write.return_value = 1
        success, message = manager.send_hex('0102')
        self.assertFalse(success)
        self.assertIn('delivery unknown', message)
        port.write.assert_called_once()
        port.close.assert_called_once()
        self.assertIsNone(manager.serial_conn)
        self.assertIsNone(manager.current_port)

    def test_timeout_disconnects_without_retry(self):
        manager = SerialManager()
        port = manager.serial_conn = Mock(is_open=True)
        port.write.side_effect = TimeoutError('simulated stalled driver')
        self.assertFalse(manager.send_hex('0102')[0])
        port.write.assert_called_once()
        self.assertIsNone(manager.serial_conn)


class FreshIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Extract the real method to avoid importing heavyweight audio/model modules.
        source = Path('app/managers/listen_manager.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        node = next(n for c in tree.body if isinstance(c, ast.ClassDef)
                    for n in c.body if isinstance(n, ast.FunctionDef) and n.name == '_execute_kws_hit')
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<actual-kws-method>', 'exec'), scope)
        cls.execute = staticmethod(scope['_execute_kws_hit'])

    def manager(self, identity):
        return SimpleNamespace(_last_speaker='old-user', _speaker_last_ts=10**12,
            _identify_from_audio=Mock(return_value=identity),
            _prompt_exclusive_to=Mock(return_value=True), log=Mock(),
            _match_user_prompts=Mock(return_value='prompt'),
            _fire_ir_for_prompt=Mock(return_value=None),
            _trigger_tv2_for_prompt=Mock())

    def test_missing_audio_does_not_use_previous_identity(self):
        manager = self.manager(None)
        self.execute(manager, 'prompt')
        manager._fire_ir_for_prompt.assert_not_called()

    def test_rejected_current_audio_does_not_use_previous_identity(self):
        manager = self.manager(None)
        self.execute(manager, 'prompt', audio=[0] * 8000)
        manager._identify_from_audio.assert_called_once()
        manager._fire_ir_for_prompt.assert_not_called()

    def test_fresh_identity_executes_as_current_user(self):
        manager = self.manager('current-user')
        self.execute(manager, 'prompt', audio=[0] * 8000)
        manager._fire_ir_for_prompt.assert_not_called()
        manager._trigger_tv2_for_prompt.assert_called_once_with(
            'current-user', 'prompt', capture_meta=None, score=0.0, raw_scores={}, source='KWS')


if __name__ == '__main__':
    unittest.main()
