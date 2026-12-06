"""IR code binding management, backed by SQLite."""
import logging

from app import storage

logger = logging.getLogger(__name__)


class IRCodeManager:
    def __init__(self, serial_manager=None):
        self._serial_manager = serial_manager

    def set_managers(self, user_manager, serial_manager):
        self._serial_manager = serial_manager

    def get_codes(self, username):
        return storage.get_ir_codes(username)

    def bind_ir_code(self, username, prompt, ir_code):
        return storage.bind_ir_code(username, prompt, ir_code)

    def test_ir(self, ir_code):
        if self._serial_manager:
            return self._serial_manager.send_hex(ir_code)
        return False, "Serial manager not initialized"
