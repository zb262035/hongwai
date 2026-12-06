"""Voice prompt management, backed by SQLite."""
import logging

from app import storage

logger = logging.getLogger(__name__)


class PromptManager:
    def get_prompts(self, username):
        return storage.get_prompts(username)

    def add_prompt(self, username, prompt):
        return storage.add_prompt(username, prompt)

    def delete_prompt(self, username, prompt):
        return storage.delete_prompt(username, prompt)
