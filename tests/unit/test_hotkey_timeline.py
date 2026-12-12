"""Contract D11: ordered keyword timeline with confirmed animation rewinds."""
import unittest
from unittest.mock import patch

from app.managers.presentation_manager import PresentationManager


def observed(page, step, seq, *, epoch=1, deck="demo", backend="native"):
    return dict(page=page, step=step, obs_seq=seq, connected=True,
                backend=backend, deck_id=deck, connection_epoch=epoch)


class HotkeyTimelineTests(unittest.TestCase):
    def setUp(self):
        self.pm = PresentationManager()
        self.pm._active = True
        # Alphabetical role order conflicts with animation order on purpose.
        self.items = [dict(page=page, click=step, username=role, anchor=key)
                      for page, step, role, key in (
                          (3, 0, 'c', '进入下页'), (2, 2, 'a', '第二动画'),
                          (2, 0, 'b', '进入本页'), (2, 1, 'z', '第一动画'))]
        with patch('app.storage.get_presentation_segments', return_value=self.items):
            self.pm.sync_from_observation(observed(2, 0, 1))
        self.assertEqual([s['click'] for s in self.pm.get_script()], [0, 1, 2, 0])

    def test_same_page_back_only_rearms_later_positions(self):
        p = self.pm
        self.assertTrue(p.handle_text('第一动画')[0])
        self.assertTrue(p.handle_text('第二动画')[0])
        pending = p.handle_live_text('进入下页', commit=False)
        p._near_miss = {'position': 3}
        p._auto_confirm_from = (0, 1)
        self.assertTrue(p.sync_from_observation(observed(2, 1, 4)))
        self.assertIsNone(p._near_miss)
        self.assertIsNone(p._auto_confirm_from)
        self.assertFalse(p.can_commit_hit(3, pending))
        self.assertIsNone(p.commit_hit(3, pending, observation=observed(3, 0, 3)))
        self.assertEqual(p.status()['current_click'], 1)
        self.assertEqual(p.status()['next_up']['anchor'], '第二动画')
        self.assertFalse(p.handle_text('第一动画')[0])
        self.assertFalse(p.handle_text('进入本页')[0])
        self.assertEqual(p.handle_live_text('第二动画')['click'], 2)
        self.assertFalse(p.handle_text('第二动画')[0])

    def test_no_step_no_rearm_or_stale_commit(self):
        p = self.pm
        p.sync_from_observation(observed(3, 0, 3))
        prior = p._progress
        pending = p.handle_live_text('进入下页', commit=False)
        self.assertTrue(p.sync_from_observation(observed(2, None, 4)))
        self.assertEqual(p._progress, prior)
        self.assertTrue(p.status()['waiting_for_step'])
        self.assertIsNone(p.handle_live_text('进入下页'))
        self.assertFalse(p.handle_text('第一动画')[0])
        self.assertFalse(p.sync_from_observation(observed(2, 0, 2)))
        self.assertTrue(p.sync_from_observation(observed(2, 0, 5)))
        self.assertIsNone(p.commit_hit(3, pending))
        self.assertTrue(p.handle_text('第一动画')[0])

    def test_backend_and_deck_reject_earlier_work(self):
        p = self.pm
        first = p.handle_live_text('第一动画', commit=False)
        p.sync_from_observation(observed(2, 0, 1, epoch=2, deck='other'))
        self.assertFalse(p.can_commit_hit(1, first))
        self.assertFalse(p.sync_from_observation(observed(1, 0, 90)))
        second = p.handle_live_text('第二动画', commit=False)
        p.sync_from_observation(observed(2, 0, 1, epoch=3, backend='html'))
        self.assertIsNone(p.commit_hit(2, second))

    def test_manual_generation_invalidates_before_page_poll(self):
        p = self.pm
        p.on_director_generation('boot', 1)
        pending = p.handle_live_text('进入下页', commit=False)
        p.on_director_generation('boot', 2)
        self.assertFalse(p.can_commit_hit(3, pending))
        self.assertIsNone(p.commit_hit(3, pending))
        self.assertEqual(p._progress, -1)

    def test_local_step_requires_two_identical_actual_observations(self):
        p = self.pm
        p.handle_text('第二动画')
        p._actual_state = lambda **_: (2, 1)
        p._poll_once()
        self.assertEqual(p._deck_step, 2)
        p._poll_once()
        self.assertEqual(p._deck_step, 1)
        self.assertTrue(p.handle_text('第二动画')[0])
