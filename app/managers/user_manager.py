"""User data management backed by SQLite."""
import logging
import re

from app import storage

logger = logging.getLogger(__name__)


def is_safe_username(username):
    """Validate username for path traversal prevention."""
    if not username:
        return False
    if re.match(r'^[\w一-龥]+$', username) is None:
        return False
    if '..' in username or '/' in username or '\\' in username:
        return False
    return True


class UserManager:
    def get_users(self):
        return storage.get_users()

    def get_user_details(self, username):
        return storage.get_user_details(username)

    def add_user(self, username):
        return storage.add_user(username)

    def delete_user(self, username):
        return storage.delete_user(username)

    def add_prompt_to_user(self, username, prompt):
        storage.add_prompt(username, prompt)

    def add_ir_code_to_user(self, username, prompt, ir_code):
        storage.bind_ir_code(username, prompt, ir_code)

    def update_voiceprint_metadata(self, username, metadata):
        storage.update_voiceprint_meta(username, metadata)
